"""Keep hosted workflow project-uv steps inside the ownership model.

The Makefile contract lives in
`tests/test_ci_environment_ownership_contract.py`. This module reads the
workflow `run` scripts and the wheel-verification steps, so a hosted entrypoint
cannot reach the project environment without the launcher.
"""

from __future__ import annotations

import pathlib as pth
import typing as typ

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from tests.helpers.workflow_shell import env_program_index, script_commands

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = pth.Path(__file__).resolve().parents[1]
_WORKFLOWS = (
    ".github/workflows/ci.yml",
    ".github/workflows/macos-lifecycle.yml",
    ".github/workflows/rust-boundaries.yml",
    ".github/workflows/loom.yml",
)
_PROJECT_UV_SUBCOMMANDS = frozenset({
    "add",
    "lock",
    "pip",
    "remove",
    "run",
    "sync",
    "venv",
})


def _is_project_uv(program: str, arguments: cabc.Sequence[str]) -> bool:
    """Return whether one shell command invokes uv against the project.

    A leading global option can hide the subcommand, so such a form is refused
    rather than guessed at. The contract then fails closed instead of accepting
    a step it cannot classify.

    Returns
    -------
    bool
        Whether the command is a project uv operation, or a uv invocation the
        contract cannot classify.
    """
    if pth.PurePath(program).name.lower().removesuffix(".exe") != "uv":
        return False
    if not arguments:
        return False
    subcommand = arguments[0]
    return subcommand in _PROJECT_UV_SUBCOMMANDS or subcommand.startswith("-")


def _unguarded_project_uv_commands(script: str) -> cabc.Iterator[str]:
    """Yield the project uv commands a workflow script runs without the guard."""
    for program, arguments in script_commands(script):
        if _is_project_uv(program, arguments):
            yield " ".join((program, *arguments))


def _job_run_scripts(job: object) -> cabc.Iterator[str]:
    """Yield every `run` script declared by one workflow job."""
    if not isinstance(job, dict):
        return
    for step in job.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("run"), str):
            yield typ.cast("str", step["run"])


def _workflow_scripts(path: pth.Path) -> cabc.Iterator[str]:
    """Yield every `run` script in a workflow file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = data.get("jobs") or {}
    for job in jobs.values():
        yield from _job_run_scripts(job)


def test_workflows_wrap_direct_project_uv_commands() -> None:
    """A hosted gate cannot reach the project environment outside the guard."""
    offenders = [
        f"{relative}: {command}"
        for relative in _WORKFLOWS
        for script in _workflow_scripts(ROOT / relative)
        for command in _unguarded_project_uv_commands(script)
    ]
    assert not offenders, "unguarded project uv commands in workflows:\n" + "\n".join(
        offenders
    )


def test_a_project_uv_command_behind_global_options_is_reported() -> None:
    """A global option must not hide a project subcommand from the contract."""
    assert list(_unguarded_project_uv_commands("uv --project . sync")) == [
        "uv --project . sync"
    ], "a project uv command with global options must be reported"


@pytest.mark.parametrize(
    "script",
    [
        "env UV_PYTHON=3.13 uv sync",
        "env -u VIRTUAL_ENV uv sync",
        "env -i -- uv sync",
        "env -- UV_PYTHON=3.13 uv sync",
    ],
)
def test_an_env_wrapped_project_uv_command_is_reported(script: str) -> None:
    """An env wrapper must not hide the command it runs."""
    assert list(_unguarded_project_uv_commands(script)) == ["uv sync"], (
        f"a project uv command behind env must be reported: {script}"
    )


@pytest.mark.parametrize("option", ["-Q", "-S"])
def test_an_unknown_env_option_is_refused(option: str) -> None:
    """An env option the helper cannot parse must not hide the program."""
    with pytest.raises(ValueError, match=r"unsupported env option"):
        list(_unguarded_project_uv_commands(f"env {option} 'uv sync'"))


@pytest.mark.parametrize("script", ["(uv sync)", "( uv run pytest )"])
def test_a_subshell_project_uv_command_is_reported(script: str) -> None:
    """Grouping syntax must not hide the command it runs."""
    assert list(_unguarded_project_uv_commands(script)), (
        f"a project uv command inside a subshell must be reported: {script}"
    )


@pytest.mark.parametrize(
    "script",
    ["uv pip install ruff", "uv pip sync requirements.txt"],
)
def test_a_uv_pip_command_is_reported(script: str) -> None:
    """A project-mutating pip route must not be treated as independent."""
    assert list(_unguarded_project_uv_commands(script)) == [script], (
        f"a uv pip command must be reported: {script}"
    )


_ASSIGNMENT = st.from_regex(r"[A-Z_][A-Z0-9_]*=[a-z0-9]*", fullmatch=True)


@given(
    assignments=st.lists(_ASSIGNMENT, max_size=3),
    boundary=st.booleans(),
)
def test_env_program_index_finds_the_program_after_assignments(
    assignments: list[str],
    boundary: bool,
) -> None:
    """Assignments before or after ``--`` cannot become the program."""
    prefix = [*assignments, *(["--"] if boundary else [])]
    words = ["env", *prefix, "uv", "sync"]
    index = env_program_index(words, 0)
    assert words[index] == "uv", f"the parser stopped at {words[index]!r}"
    assert index == len(words) - 2, f"the program index is wrong: {index}"


@given(option=st.sampled_from(["-Q", "-S", "--unknown"]))
def test_unsupported_env_options_are_refused(option: str) -> None:
    """An unknown env option raises rather than becoming the program."""
    with pytest.raises(ValueError, match=r"unsupported env option"):
        env_program_index(["env", option, "uv", "sync"], 0)


@given(value=st.sampled_from(["VAR", "PATH", "elsewhere"]))
def test_env_value_options_consume_their_value(value: str) -> None:
    """A value-taking env option skips its operand."""
    words = ["env", "-u", value, "uv", "sync"]
    assert env_program_index(words, 0) == 3, "the option value must be skipped"


_ENV_FORM = st.one_of(
    st.sampled_from([
        ("-0",),
        ("--debug",),
        ("--ignore-environment",),
        ("--null",),
        ("-i",),
        ("-v",),
    ]),
    st.tuples(
        st.sampled_from(["-u", "--unset"]),
        st.sampled_from(["VIRTUAL_ENV", "UV_PYTHON"]),
    ),
    st.tuples(
        st.sampled_from(["-C", "--chdir"]),
        st.sampled_from(["worktree", "sub"]),
    ),
    st.tuples(_ASSIGNMENT),
)


@given(
    forms=st.lists(_ENV_FORM, max_size=4),
    boundary=st.booleans(),
    trailing=st.lists(_ASSIGNMENT, max_size=2),
    nested=st.booleans(),
)
def test_generated_env_wrapper_forms_name_the_first_program(
    forms: list[tuple[str, ...]],
    boundary: bool,
    trailing: list[str],
    nested: bool,
) -> None:
    """Every generated wrapper form resolves to the first non-option program."""
    options = [word for form in forms for word in form]
    words = [
        "env",
        *(["env"] if nested else []),
        *options,
        *(["--"] if boundary else []),
        *trailing,
        "uv",
        "sync",
    ]
    index = env_program_index(words, 0)
    assert words[index] == "uv", f"the wrapper stopped at {words[index]!r}: {words}"
    assert index == len(words) - 2, f"the program index is wrong: {index} in {words}"
    assert list(script_commands(" ".join(words))) == [("uv", ("sync",))], (
        f"the script scanner misread the wrapper: {words}"
    )


def test_a_guarded_project_uv_command_is_accepted() -> None:
    """The launcher owns every uv command after its ``--`` separator."""
    script = (
        'python3 "${GITHUB_WORKSPACE}/scripts/environment_lock.py" '
        '--worktree "${GITHUB_WORKSPACE}" -- uv --project . sync'
    )
    assert not list(_unguarded_project_uv_commands(script)), (
        "a guarded uv command must not be reported"
    )


def test_a_uv_tool_command_is_not_a_project_operation() -> None:
    """Tool and build routes use their own environments and are allowed."""
    assert not list(_unguarded_project_uv_commands('uv tool install "mbake==1.9.1"')), (
        "a uv tool command must not be treated as a project operation"
    )


def test_the_known_hosted_project_uv_steps_are_wrapped() -> None:
    """The direct project steps that existed when the model was adopted stay wrapped."""
    expected = {
        ".github/workflows/macos-lifecycle.yml": 2,
        ".github/workflows/rust-boundaries.yml": 1,
        ".github/workflows/loom.yml": 1,
        ".github/workflows/ci.yml": 2,
    }
    for relative, count in expected.items():
        text = (ROOT / relative).read_text(encoding="utf-8")
        found = text.count("environment_lock.py")
        assert found >= count, (
            f"{relative} must route at least {count} project uv steps through "
            f"the guard; found {found}"
        )


def _named_step_script(steps: object, name: str) -> str | None:
    """Return a matching step's script, or ``None`` when it is absent."""
    if not isinstance(steps, list):
        return None
    for step in steps:
        if isinstance(step, dict) and step.get("name") == name:
            return typ.cast("str", step.get("run", ""))
    return None


def _wheel_verify_script(name: str) -> str:
    """Return one wheel-verification step's shell script."""
    data = yaml.safe_load(
        (ROOT / ".github/workflows/build-wheels.yml").read_text(encoding="utf-8")
    )
    for job in (data.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        script = _named_step_script(job.get("steps"), name)
        if script is not None:
            return script
    message = f"the wheel workflow must declare the step {name!r}"
    raise AssertionError(message)


@pytest.mark.parametrize(
    ("step_name", "venv_path"),
    [
        (
            "Install pure Python wheel, then native wheel",
            "${VERIFY_ROOT}/venv",
        ),
        (
            "Verify the native wheel on the newest interpreter",
            "${VERIFY_ROOT}/venv-newest",
        ),
    ],
    ids=["current-interpreter", "newest-interpreter"],
)
def test_wheel_verification_uses_a_disposable_environment(
    step_name: str,
    venv_path: str,
) -> None:
    """Each wheel-verification step owns and cleans its own environment."""
    script = _wheel_verify_script(step_name)
    assert "VERIFY_ROOT=$(mktemp -d)" in script, (
        f"{step_name} must create its own disposable root"
    )
    assert "trap 'rm -rf \"${VERIFY_ROOT}\"' EXIT" in script, (
        f"{step_name} must clean its disposable root on exit"
    )
    assert f'-m venv "{venv_path}"' in script, (
        f"{step_name} must create its environment beneath its own root"
    )
    assert f'source "{venv_path}/bin/activate"' in script, (
        f"{step_name} must activate the environment it created"
    )
    assert "python -m venv .venv" not in script, (
        f"{step_name} must not create the checkout .venv"
    )
    assert ".venv-newest" not in script, (
        f"{step_name} must not create a checkout .venv-newest"
    )
