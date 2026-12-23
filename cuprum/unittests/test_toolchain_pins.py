"""Tests for the lint and typecheck toolchain pins staying synchronized.

The ty, Pylint and Astroid versions are pinned in four places: the Makefile
defaults (`TY_VERSION ?=`), the workflow-level ``env`` block in
``.github/workflows/ci.yml`` (which overrides the Makefile defaults via ``?=``
semantics), the ``ty==`` dev dependency in ``pyproject.toml`` (which pins the
virtual environment's copy for editors and ad hoc use), and the resolved
entries in ``uv.lock``. A mismatch between any two sites means CI and local
runs lint or typecheck with different rule sets, so drift must fail on the
pull request that introduces it.

Ruff has no Makefile or workflow literal: its Make default reads the
``ruff==`` dev pin from ``pyproject.toml`` at runtime, through the same
standard-library reader the synchronization gate uses. These tests read the
canonical Ruff pin, check it against ``uv.lock``, verify the effective Make
command uses it and honours an override, and prove an unreadable manifest
fails before Ruff is invoked.

Only the workflow-level ``env`` may set those pins. A job- or step-scoped
``env`` entry overrides it for that scope, so one job could lint with a
version the parity assertions never read; a separate test refuses any such
redefinition.

These tests assert parity between the sites and that each pin has a
release-version shape; they deliberately do not assert a specific version,
so routine bump commits touching all sites together pass without editing
this module.

The df12-python-lints git ref is selected twice — ``DF12_PYTHON_LINTS_REF``
in the Makefile and the git URL in the pyproject dev group — and gets the
same parity treatment. Both must be a full commit SHA: the multi-process fix has
no release tag yet.
"""

from __future__ import annotations

import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - reads fixed local Makefile recipes.
import tomllib
import typing as typ

import pytest

from cuprum.unittests._timeout_lane_support import (
    EXPECTED_NEXTEST_MIN_VERSION,
    declared_minimum_nextest_version,
)
from cuprum.unittests._tool_pin_support import (
    VERSION_RE,
    read_lock_pin,
    read_makefile_pin,
    read_pyproject_pin,
)
from cuprum.unittests.test_doctest_warning_contract import DEV_FAST_TOOLCHAIN
from tests.helpers import strict_yaml
from tests.helpers.docs import repo_root

if typ.TYPE_CHECKING:
    import pathlib as pth

#: (tool package name, Makefile/ci.yml env var name, human-readable subject)
#: for each lint/typecheck tool whose pin is synchronized across literal sites.
#: Ruff is excluded because its Make default is resolved from the manifest.
_TOOL_PIN_SITES = (
    ("ty", "TY_VERSION", "ty"),
    ("pylint", "PYLINT_VERSION", "Pylint"),
    ("astroid", "ASTROID_VERSION", "Astroid"),
)

#: Tools that have no derived literal site but whose manifest and lock entries
#: must still agree.
_CANONICAL_ONLY_TOOLS = ("ruff",)

_DF12_PYPROJECT_REF_RE = re.compile(
    r"df12-python-lints @ git\+https://github\.com/leynos/df12-python-lints"
    r"\.git@(\S+)"
)


class StepInputs(typ.TypedDict, total=False):
    """Inputs read from a CI workflow step."""

    key: str
    toolchain: str
    version: str


# `with` is a Python keyword, so declare that TypedDict key functionally.
_StepWith = typ.TypedDict("_StepWith", {"with": StepInputs}, total=False)


class Step(_StepWith, total=False):
    """Fields read from a CI workflow step."""

    name: str
    run: str
    uses: str


class Job(typ.TypedDict, total=False):
    """Fields read from the lint-test CI job."""

    env: dict[str, str]
    steps: list[Step]


class Workflow(typ.TypedDict, total=False):
    """Fields read from the CI workflow document."""

    env: dict[str, str]
    jobs: dict[str, Job]


def _ci_workflow(root: pth.Path) -> Workflow:
    """Read the CI workflow after verifying its outer mapping shape."""
    # The strict loader refuses a document declaring one key twice, which a
    # plain `safe_load` would silently resolve to the last value; a pinned
    # variable in the discarded half would then never be scanned.
    workflow = strict_yaml.load(
        (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"),
        "ci.yml",
    )
    assert isinstance(workflow, dict), "ci.yml must parse to a mapping"
    return typ.cast("Workflow", workflow)


def _read_workflow_env(root: pth.Path, name: str) -> str:
    """Read a workflow-level env value from ci.yml."""
    workflow = _ci_workflow(root)
    env = workflow.get("env")
    assert isinstance(env, dict), "ci.yml must declare a workflow-level env block"
    value = env.get(name)
    assert isinstance(value, str), f"ci.yml env must pin {name} as a string"
    return value


def _lint_test_job(root: pth.Path) -> Job:
    """Read the lint-test job from the CI workflow."""
    return _workflow_job(root, "lint-test")


def _workflow_job(root: pth.Path, name: str) -> Job:
    """Read a named job from the CI workflow."""
    workflow = _ci_workflow(root)
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "ci.yml must declare a jobs mapping"
    job = jobs.get(name)
    assert isinstance(job, dict), f"ci.yml must declare the {name!r} job"
    return job


def _lint_test_step(job: Job, name: str) -> Step:
    """Read a named step from the lint-test job."""
    return _workflow_job_step(job, name, "lint-test")


def _workflow_job_step(job: Job, name: str, job_name: str) -> Step:
    """Read a named step from a CI workflow job."""
    steps = job.get("steps")
    assert isinstance(steps, list), f"the {job_name!r} job must declare steps"
    for step in typ.cast("list[object]", steps):
        if not isinstance(step, dict) or step.get("name") != name:
            continue
        return typ.cast("Step", step)
    pytest.fail(f"the {job_name!r} job must declare an {name!r} step")


def _lint_test_step_script(job: Job, name: str) -> str:
    """Read the named run script from the lint-test job."""
    script = _lint_test_step(job, name).get("run")
    assert isinstance(script, str), f"the {name!r} step must run a script"
    return script


def _dev_dependencies(root: pth.Path) -> list[str]:
    """Read the pyproject dev dependency group."""
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    dev = pyproject.get("dependency-groups", {}).get("dev")
    assert isinstance(dev, list), "pyproject.toml must declare a dev group"
    return dev


def _read_pin_sites(root: pth.Path, tool: str, env_name: str) -> dict[str, str]:
    """Read one tool's version pin from every synchronized location."""
    return {
        "Makefile": read_makefile_pin(root, env_name),
        "ci.yml": _read_workflow_env(root, env_name),
        "pyproject.toml": read_pyproject_pin(root, tool),
        "uv.lock": read_lock_pin(root, tool),
    }


def _read_modern_stable_pin_sites(root: pth.Path) -> dict[str, str]:
    """Read the modern compiler pin from Makefile, CI, and the guide."""
    makefile = (root / "Makefile").read_text(encoding="utf-8")
    match = re.search(
        r"^override MODERN_STABLE_TOOLCHAIN := (\S+)$", makefile, re.MULTILINE
    )
    assert match is not None, "Makefile must own the explicit modern stable pin"

    environment = _workflow_job(root, "modern-stable").get("env")
    assert isinstance(environment, dict), "modern-stable must declare its toolchain pin"
    ci_pin = environment.get("MODERN_STABLE_TOOLCHAIN")
    assert isinstance(ci_pin, str), "CI must pin MODERN_STABLE_TOOLCHAIN"

    guide = (root / "docs/developers-guide.md").read_text(encoding="utf-8")
    guide_match = re.search(
        r"Modern-stable\s+validation\s+is\s+pinned\s+to\s+Rust/Cargo\s+`([\d.]+)`\.",
        guide,
    )
    assert guide_match is not None, "the developer guide must publish the modern pin"
    return {"Makefile": match.group(1), "ci.yml": ci_pin, "guide": guide_match.group(1)}


def test_modern_stable_pin_agrees_across_make_ci_and_developer_guide() -> None:
    """Keep the independent validation compiler pin synchronized everywhere."""
    root = repo_root()
    pins = _read_modern_stable_pin_sites(root)
    _assert_pins_agree(pins, "modern stable")
    make_pin = pins["Makefile"]
    assert make_pin != "1.98.0", "Rust 1.98.0 has a known vtable miscompilation"
    assert make_pin != read_makefile_pin(root, "MSRV_TOOLCHAIN"), (
        "modern stable must remain distinct from the published MSRV toolchain"
    )
    rust_toolchain = (root / "rust/rust-toolchain.toml").read_text(encoding="utf-8")
    assert make_pin not in rust_toolchain, (
        "the modern validation pin must not replace the workspace toolchain"
    )


def _expanded_make_recipes(
    root: pth.Path,
    *,
    targets: tuple[str, ...] = ("lint", "typecheck"),
    extra_variables: dict[str, str] | None = None,
) -> str:
    """Return the dry-run expansion of the requested Makefile recipes."""
    make_executable = shutil.which("make")
    assert make_executable is not None, "make must be available to expand recipes"
    # The fixed local Makefile command only expands recipes; it runs no target.
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [
            make_executable,
            "--dry-run",
            *(f"{name}={value}" for name, value in (extra_variables or {}).items()),
            *targets,
        ],
        check=True,
        shell=False,
        cwd=root,
        capture_output=True,
        encoding="utf-8",
    )
    return completed.stdout


def _assert_pins_agree(pins: dict[str, str], subject: str) -> None:
    """Assert every pin site carries the same value."""
    assert len(set(pins.values())) == 1, (
        f"Expected one {subject} pin across all sites, found {pins!r}"
    )


@pytest.mark.parametrize(
    ("tool", "env_name", "subject"),
    _TOOL_PIN_SITES,
    ids=[subject for _, _, subject in _TOOL_PIN_SITES],
)
def test_tool_pins_are_synchronized(tool: str, env_name: str, subject: str) -> None:
    """A tool's pin is identical in the Makefile, CI, pyproject, and lockfile."""
    _assert_pins_agree(_read_pin_sites(repo_root(), tool, env_name), subject)


def _pinned_sites(root: pth.Path) -> list[tuple[str, str, str]]:
    """Return every ``(tool, site, value)`` triple a pin assertion covers."""
    derived = [
        (tool, site, value)
        for tool, env_name, _subject in _TOOL_PIN_SITES
        for site, value in _read_pin_sites(root, tool, env_name).items()
    ]
    canonical_only = [
        (tool, site, value)
        for tool in _CANONICAL_ONLY_TOOLS
        for site, value in _read_canonical_only_sites(root, tool).items()
    ]
    return derived + canonical_only


def _assert_release_version(tool: str, site: str, value: str) -> None:
    """Assert one site pins an exact dotted release version."""
    assert VERSION_RE.fullmatch(value), (
        f"{site} pins {tool} as {value!r}, which is not an exact dotted release version"
    )


def test_ruff_and_ty_pins_are_release_versions() -> None:
    """Each pin is an exact release version, not a range or wildcard."""
    for tool, site, value in _pinned_sites(repo_root()):
        _assert_release_version(tool, site, value)


def _read_canonical_only_sites(root: pth.Path, tool: str) -> dict[str, str]:
    """Read a tool's manifest declaration and lock entry."""
    return {
        "pyproject.toml": read_pyproject_pin(root, tool),
        "uv.lock": read_lock_pin(root, tool),
    }


@pytest.mark.parametrize("tool", _CANONICAL_ONLY_TOOLS, ids=["Ruff"])
def test_canonical_only_pins_match_the_lockfile(tool: str) -> None:
    """A tool without derived literals still has its lock entry verified."""
    _assert_pins_agree(_read_canonical_only_sites(repo_root(), tool), tool)


def _env_scopes(job: dict[str, object]) -> list[tuple[str, object]]:
    """Return a job's ``env`` and each of its steps' ``env``, by scope name."""
    scopes: list[tuple[str, object]] = [("job", job.get("env"))]
    steps = job.get("steps")
    if isinstance(steps, list):
        scopes.extend(
            (f"step {step.get('name')!r}", step.get("env"))
            for step in typ.cast("list[object]", steps)
            if isinstance(step, dict)
        )
    return scopes


def test_no_job_or_step_env_redefines_a_tool_pin() -> None:
    """Only the workflow-level env may set a synchronized tool pin.

    A job- or step-scoped ``env`` entry overrides the workflow-level value for
    that scope alone. Such an entry would make one job lint with a version the
    parity assertions never read, so the drift would be invisible to every
    other test in this module.
    """
    workflow = _ci_workflow(repo_root())
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "ci.yml must declare a jobs mapping"
    pinned = {env_name for _, env_name, _ in _TOOL_PIN_SITES} | {"RUFF_VERSION"}

    offenders: list[str] = []
    for job_name, job in jobs.items():
        declarations = typ.cast("dict[str, object]", job)
        for scope, environment in _env_scopes(declarations):
            if not isinstance(environment, dict):
                continue
            offenders.extend(
                f"{job_name}:{scope}:{name}"
                for name in sorted(pinned)
                if name in environment
            )

    assert not offenders, (
        "a job or step env entry overrides the workflow-level tool pin for "
        f"its own scope only; found {offenders}"
    )


def test_python_ci_installs_the_doctest_toolchain_before_running_tests() -> None:
    """Keep the doctest's pinned nightly ready before pytest starts its timeout."""
    root = repo_root()
    job = _workflow_job(root, "typecheck-test")
    environment = job.get("env")
    assert isinstance(environment, dict), "typecheck-test must declare an env block"
    expected_toolchain = read_makefile_pin(root, "DEV_FAST_TOOLCHAIN")
    assert expected_toolchain == DEV_FAST_TOOLCHAIN, (
        "the doctest warning test must use the Makefile's dev-fast toolchain"
    )
    assert environment.get("DEV_FAST_TOOLCHAIN") == expected_toolchain, (
        "the typecheck-test job must expose the pinned dev-fast toolchain"
    )

    install = _workflow_job_step(
        job, "Install dev-fast doctest toolchain", "typecheck-test"
    )
    install_condition = typ.cast("dict[str, object]", install).get("if")
    assert install_condition is None, (
        "every leg runs pytest, so nothing may gate the doctest toolchain"
    )
    install_command = install.get("run")
    assert install_command == (
        'rustup toolchain install "$DEV_FAST_TOOLCHAIN" --profile minimal'
    ), "CI must install the pinned doctest toolchain before pytest"

    steps = job.get("steps")
    assert isinstance(steps, list), "typecheck-test must declare steps"
    step_names = [
        step.get("name")
        for step in typ.cast("list[object]", steps)
        if isinstance(step, dict)
    ]
    assert step_names.index("Install dev-fast doctest toolchain") < step_names.index(
        "Run tests"
    ), "the doctest toolchain must be installed before the Python suite"


def test_mdtablefix_uses_its_pinned_prebuilt_installer() -> None:
    """The formatter uses a pinned prebuilt installer, not a Rust fallback."""
    job = _lint_test_job(repo_root())
    toolchain_setup = _lint_test_step(job, "Install project Rust toolchain")
    toolchain_configuration = toolchain_setup.get("with")
    assert isinstance(toolchain_configuration, dict), (
        "the Install project Rust toolchain CI mapping must declare a with field"
    )
    assert toolchain_configuration.get("toolchain") == "1.88.0", (
        "the Install project Rust toolchain CI mapping must keep with.toolchain "
        "at 1.88.0"
    )

    environment = job.get("env")
    assert isinstance(environment, dict), "the lint-test job must declare env"
    assert environment.get("MDTABLEFIX_VERSION") == "0.6.1", (
        "the lint-test CI mapping must set env.MDTABLEFIX_VERSION to 0.6.1"
    )
    assert "MDTABLEFIX_RUST_VERSION" not in environment, (
        "the lint-test CI mapping must not retain the removed formatter source "
        "toolchain pin"
    )

    cache = _lint_test_step(job, "Cache mdtablefix")
    cache_configuration = cache.get("with")
    assert isinstance(cache_configuration, dict), (
        "the Cache mdtablefix CI mapping must declare a with field"
    )
    cache_key = cache_configuration.get("key")
    assert isinstance(cache_key, str), (
        "the Cache mdtablefix CI mapping must declare with.key as a string"
    )
    for name in (
        "MDTABLEFIX_VERSION",
        "UBUNTU_RELEASE",
        "CACHE_GENERATION",
    ):
        assert f"env.{name}" in cache_key, (
            f"the Cache mdtablefix CI mapping must include {name} in with.key"
        )

    whitaker_installer = _lint_test_step(job, "Install Whitaker")
    whitaker_uses = whitaker_installer.get("uses")
    assert isinstance(whitaker_uses, str), (
        "the Install Whitaker CI step must declare uses"
    )
    assert whitaker_uses.startswith(
        "leynos/shared-actions/.github/actions/install-whitaker@"
    ), "the Install Whitaker CI step must use the shared installer"
    assert whitaker_installer.get("with") is None, (
        "the shared Whitaker installer pins its own installer version"
    )


def test_make_lint_and_typecheck_use_the_pinned_tool_commands() -> None:
    """The dry-run recipes invoke Ruff and ty through their synchronized pins."""
    root = repo_root()
    recipes = _expanded_make_recipes(root)
    ruff_pin = read_pyproject_pin(root, "ruff")
    ty_pin = read_makefile_pin(root, "TY_VERSION")

    assert f"uv tool run --from 'ruff=={ruff_pin}' ruff check" in recipes, (
        "make lint must run Ruff through the pinned uv tool command"
    )
    # The grouped typecheck script runs ty inside a quoted shell command, so
    # the pin may be spelled with either quote style after Make expands it.
    quote = r"(?:'\"'\"'|[\"'])?"
    ty_check = re.compile(
        rf"uv tool run --from {quote}ty=={re.escape(ty_pin)}{quote} "
        r"ty check --python \.venv"
    )
    assert ty_check.search(recipes), (
        "make typecheck must run ty through its pin against the project venv"
    )


def test_a_command_variable_override_reaches_the_grouped_typecheck() -> None:
    """Overriding TY still replaces both ty invocations in the group."""
    recipes = _expanded_make_recipes(
        repo_root(),
        extra_variables={"TY": "/opt/ty-override"},
    )
    assert "/opt/ty-override --version" in recipes, (
        "the grouped typecheck must run the overridden TY version probe"
    )
    assert "/opt/ty-override check --python .venv" in recipes, (
        "the grouped typecheck must run the overridden TY inspection"
    )


def test_a_command_variable_override_reaches_the_grouped_develop() -> None:
    """Overriding MATURIN still replaces the grouped native install."""
    recipes = _expanded_make_recipes(
        repo_root(),
        targets=("modern-stable-develop",),
        extra_variables={"MATURIN": "/opt/maturin-override"},
    )
    assert "/opt/maturin-override develop" in recipes, (
        "the grouped modern-stable develop must honour the MATURIN override"
    )


@pytest.mark.parametrize(
    ("variable", "tool"),
    [("RUFF_VERSION", "ruff"), ("TY_VERSION", "ty")],
    ids=["ruff", "ty"],
)
def test_a_tool_pin_override_reaches_the_recipes(variable: str, tool: str) -> None:
    """A command-line pin override substitutes into the expanded recipes.

    This is the mechanism a contributor or a bisect uses to run one lint or
    typecheck pass at another version. It must reach the command that runs,
    not merely the variable that would have defaulted.
    """
    root = repo_root()
    default = (
        read_pyproject_pin(root, tool)
        if variable == "RUFF_VERSION"
        else read_makefile_pin(root, variable)
    )
    override = "9.9.9"
    assert override != default, (
        f"the override must differ from the {variable} default {default!r}"
    )

    recipes = _expanded_make_recipes(root, extra_variables={variable: override})

    assert f"{tool}=={override}" in recipes, (
        f"make lint must honour the {variable} override"
    )
    assert f"{tool}=={default}" not in recipes, (
        f"the {variable} default must not survive an explicit override"
    )


def test_python_lint_passes_the_whole_estate_to_interrogate() -> None:
    """The lint recipe interrogates every Python scope at 100 per cent."""
    root = repo_root()
    recipes = _expanded_make_recipes(root)
    assert (
        "interrogate --fail-under 100 benchmarks conftest.py cuprum scripts tests"
        in recipes
    ), "make lint must pass the whole Python estate to interrogate"


def test_interrogate_targets_override_reaches_the_lint_recipe() -> None:
    """An INTERROGATE_TARGETS override substitutes into the interrogate recipe."""
    recipes = _expanded_make_recipes(
        repo_root(),
        extra_variables={"INTERROGATE_TARGETS": "cuprum tests"},
    )
    assert "interrogate --fail-under 100 cuprum tests" in recipes, (
        "make lint must honour the INTERROGATE_TARGETS override"
    )
    assert "interrogate --fail-under 100 benchmarks" not in recipes, (
        "the default estate scopes must not survive an explicit override"
    )


def test_markdownlint_selects_regular_markdown_files_with_local_tools() -> None:
    """The recipe selects every supported regular file through the local PATH."""
    recipes = _expanded_make_recipes(repo_root(), targets=("markdownlint",))
    assert "--cached --others --exclude-standard" in recipes, (
        "markdownlint must include untracked files and exclude ignored files"
    )
    assert "'*.md' '*.markdown' '*.mdx'" in recipes, (
        "markdownlint must select every supported Markdown extension"
    )
    assert '[ -f "$markdown_file" ] && [ ! -L "$markdown_file" ]' in recipes, (
        "markdownlint must restrict selection to regular, non-symlink files"
    )
    assert re.search(r'PATH="[^"]+" xargs -0 -r markdownlint-cli2', recipes), (
        "markdownlint must resolve its executable through LOCAL_TOOL_ENV"
    )


def _read_df12_refs(root: pth.Path) -> dict[str, str]:
    """Read the df12-python-lints git ref from both configured locations."""
    df12_deps = [
        match.group(1)
        for dep in _dev_dependencies(root)
        if (match := _DF12_PYPROJECT_REF_RE.search(dep)) is not None
    ]
    assert len(df12_deps) == 1, (
        f"expected exactly one df12-python-lints git dependency, found {df12_deps!r}"
    )
    return {
        "Makefile": read_makefile_pin(root, "DF12_PYTHON_LINTS_REF"),
        "pyproject.toml": df12_deps[0],
    }


def test_df12_python_lints_refs_are_synchronized() -> None:
    """The df12-python-lints ref matches between the Makefile and pyproject."""
    _assert_pins_agree(_read_df12_refs(repo_root()), "df12-python-lints")


def test_df12_python_lints_refs_are_full_commit_shas() -> None:
    """Both df12-python-lints refs are full commit SHAs, which cannot move."""
    for site, ref in _read_df12_refs(repo_root()).items():
        assert re.fullmatch(r"[0-9a-f]{40}", ref), (
            f"{site} selects df12-python-lints at {ref!r}, not a full commit SHA"
        )


def test_the_nextest_floor_agrees_between_the_config_and_the_makefile() -> None:
    """Both sites must state the floor the coverage lane depends on.

    There is no workflow-level third site, unlike Ruff and ty: the coverage
    action installs its own nextest from a checksummed archive. The
    configuration's declaration is enforced by any nextest from 0.9.55; the
    Makefile's check covers the older releases, which ignore the declaration
    as an unrecognized key and would otherwise discard the whole-run budget
    silently while every other assertion still passed.
    """
    root = repo_root()
    floor = "NEXTEST_MIN_VERSION"
    sites = {
        "Makefile": read_makefile_pin(root, floor),
        "rust/.config/nextest.toml": declared_minimum_nextest_version(),
    }
    assert set(sites.values()) == {EXPECTED_NEXTEST_MIN_VERSION}, (
        f"the nextest floor is {sites!r}, not everywhere "
        f"{EXPECTED_NEXTEST_MIN_VERSION!r}; a site left behind certifies a "
        "floor the others no longer enforce"
    )


def _pylint_targets(command: str) -> frozenset[str]:
    """Return the target operands of one classic-Pylint command line."""
    _, _, operands = command.partition(" -m pylint ")
    return frozenset(token for token in operands.split() if not token.startswith("-"))


#: The test roots classic Pylint must name directly: none is a package, so the
#: recursive walk would otherwise skip every module beneath it.
NON_PACKAGE_TEST_ROOTS = frozenset({
    "cuprum/unittests",
    "scripts/tests",
    "tests/behaviour",
    "tests/features",
})


def test_pylint_contract_covers_non_package_test_directories() -> None:
    """The Makefile supplies skipped test directories as direct Pylint targets.

    Each pass is read from its own command line. Searching their combined
    output cannot tell which contributed a target: dropping
    ``cuprum/unittests`` from the strict pass would leave the relaxed pass
    still naming it, so the contract would pass while the strict pass quietly
    stopped inspecting the package. The two passes are told apart by the
    ``--disable=too-many-lines`` exemption, the only flag that separates them.
    """
    recipes = _expanded_make_recipes(repo_root(), targets=("pylint-classic",))
    assert "pylint-pypy" not in recipes
    assert "--jobs=0" in recipes

    commands = [line for line in recipes.splitlines() if " -m pylint " in line]
    relaxed = [line for line in commands if "--disable=too-many-lines" in line]
    strict = [line for line in commands if "--disable=too-many-lines" not in line]
    assert len(relaxed) == 1, (
        f"classic Pylint must run exactly one relaxed pass; found {len(relaxed)} "
        f"of {len(commands)} invocations"
    )
    assert len(strict) == 1, (
        f"classic Pylint must run exactly one strict pass; found {len(strict)} "
        f"of {len(commands)} invocations"
    )

    strict_targets = _pylint_targets(strict[0])
    relaxed_targets = _pylint_targets(relaxed[0])
    assert NON_PACKAGE_TEST_ROOTS.issubset(relaxed_targets), (
        "the relaxed pass must name each non-package test root directly; "
        f"missing {sorted(NON_PACKAGE_TEST_ROOTS - relaxed_targets)}"
    )
    repeated = NON_PACKAGE_TEST_ROOTS & strict_targets
    assert not repeated, (
        "the strict pass must not repeat the relaxed pass's roots; they are "
        f"filtered out of it, but found {sorted(repeated)}"
    )
    assert "cuprum" in strict_targets, (
        "the strict pass must still inspect the package root, which is what "
        "reaches every module under the real packages"
    )


def test_df12_retains_its_separate_package_root_target_scope() -> None:
    """DF12 keeps its existing scope while classic Pylint covers extra roots."""
    makefile = (repo_root() / "Makefile").read_text(encoding="utf-8")
    targets = "benchmarks conftest.py cuprum scripts tests"
    assert f"DF12_PYLINT_TARGETS ?= {targets}" in makefile
    assert "$(DF12_PYLINT) $(DF12_PYLINT_TARGETS)" in makefile


def test_ambrleaks_runs_in_an_isolated_cpython_environment() -> None:
    """Snapshot scanning must not recreate the project virtual environment."""
    makefile = (repo_root() / "Makefile").read_text(encoding="utf-8")
    assert (
        "$(GUARDED_UV) run --isolated --python $(DF12_PYTHON) ambrleaks" in makefile
    ), "ambrleaks must keep its isolated environment under the worktree guard"
