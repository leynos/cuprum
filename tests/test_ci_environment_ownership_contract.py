"""Keep every project-environment command inside the ownership model.

The Makefile contract is read from the parsed document rather than by a
substring search, so a command hidden inside a variable, a commented-out line,
or a continuation cannot satisfy it. The workflow contract reads the `run`
scripts that actually execute. The bootstrap contract refuses any import that
would make the launcher depend on the environment it protects.
"""

from __future__ import annotations

import ast
import pathlib as pth
import re
import typing as typ

import yaml

from tests.helpers.makeutil import makeutil_document
from tests.helpers.recipe_read import (
    command_program,
    command_segments,
    recipe_tokens,
)
from tests.helpers.workflow_shell import script_runs_command

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = pth.Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "environment_lock.py"
GUARD_BACKEND = ROOT / "scripts" / "environment_lock_backend.py"
GUARD_POLICY = ROOT / "scripts" / "environment_lock_policy.py"
GUARDED_UV_REFERENCE = "$(GUARDED_UV)"
GUARD_REFERENCE = "$(UV_GUARD)"
_ALLOWED_UV_VARIABLES = frozenset({"TOOLS", "UV"})
_STDLIB_ROOTS = frozenset({
    "__future__",
    "argparse",
    "collections",
    "contextlib",
    "dataclasses",
    "fcntl",
    "importlib",
    "math",
    "msvcrt",
    "os",
    "pathlib",
    "subprocess",
    "sys",
    "time",
    "typing",
})

_WORKFLOWS = (
    ".github/workflows/ci.yml",
    ".github/workflows/macos-lifecycle.yml",
    ".github/workflows/rust-boundaries.yml",
    ".github/workflows/loom.yml",
)


def _normalize(recipe: str) -> str:
    """Collapse recipe continuations and Make's leading control characters."""
    return re.sub(r"\\\n[ \t]*", " ", recipe).lstrip("@+-")


def _steps(document: dict[str, typ.Any]) -> cabc.Iterator[tuple[tuple[str, ...], str]]:
    """Yield each rule's targets and one recipe entry's shell text."""
    for rule in typ.cast("list[dict[str, typ.Any]]", document["rules"]):
        targets = tuple(typ.cast("list[str]", rule.get("targets") or []))
        for step in typ.cast("list[dict[str, typ.Any]]", rule.get("recipes") or []):
            yield targets, _normalize(typ.cast("str", step.get("text", "")))


def _uses_guard(words: cabc.Sequence[str]) -> bool:
    """Return whether the command carries a guard reference."""
    return GUARDED_UV_REFERENCE in words or GUARD_REFERENCE in words


def _is_tool_probe(words: cabc.Sequence[str]) -> bool:
    """Return whether the command is the ``command -v uv`` tool check."""
    return command_program(words) == "command" and "-v" in words


def _unguarded_uv(words: cabc.Sequence[str]) -> bool:
    """Return whether one command segment reaches uv without the guard."""
    if "$(UV)" in words:
        return not _uses_guard(words)
    if "uv" not in words:
        return False
    return not _uses_guard(words) and not _is_tool_probe(words)


def _bare_uv_commands(document: dict[str, typ.Any]) -> list[str]:
    """Return recipe commands that invoke uv without the guard."""
    return [
        f"{targets}: {recipe}"
        for targets, recipe in _steps(document)
        if any(
            _unguarded_uv(words)
            for _index, words in command_segments(recipe_tokens(recipe))
        )
    ]


def _direct_uv_reference(tokens: cabc.Sequence[str]) -> bool:
    """Return whether a command variable uses ``$(UV)`` without the guard."""
    return "$(UV)" in tokens and not _uses_guard(tokens)


def _variable_bypasses_guard(name: str, tokens: cabc.Sequence[str]) -> bool:
    """Return whether a non-executable variable reaches uv directly."""
    return _direct_uv_reference(tokens) and name not in _ALLOWED_UV_VARIABLES


def _bare_uv_variables(document: dict[str, typ.Any]) -> list[str]:
    """Return command variables that invoke uv without the guard."""
    found: list[str] = []
    for record in typ.cast("list[dict[str, typ.Any]]", document["variables"]):
        name = typ.cast("str", record.get("name", ""))
        raw = typ.cast("str", record.get("raw_value", ""))
        try:
            tokens = recipe_tokens(_normalize(raw))
        except ValueError:
            # A value the shell itself cannot tokenize is not a command
            # variable this contract can reason about; the recipe scan and the
            # named command variables still cover every uv invocation.
            continue
        if _variable_bypasses_guard(name, tokens):
            found.append(f"{name} = {raw}")
            continue
        if "uv" not in tokens:
            continue
        if name in _ALLOWED_UV_VARIABLES:
            continue
        if GUARDED_UV_REFERENCE in raw or GUARD_REFERENCE in raw:
            continue
        found.append(f"{name} = {raw}")
    return found


def _variable(document: dict[str, typ.Any], name: str) -> str:
    """Return one Make variable's raw value, refusing a missing definition."""
    for record in typ.cast("list[dict[str, typ.Any]]", document["variables"]):
        if record.get("name") == name:
            return typ.cast("str", record.get("raw_value", ""))
    message = f"the Makefile must assign {name}"
    raise AssertionError(message)


def test_every_recipe_uv_command_uses_the_guard() -> None:
    """A recipe cannot reach uv without first taking the worktree lock."""
    bare = _bare_uv_commands(makeutil_document())
    assert not bare, "unguarded uv commands in Make recipes:\n" + "\n".join(bare)


def test_every_command_variable_uses_the_guard() -> None:
    """A variable expansion cannot hide a bare uv command from the contract."""
    bare = _bare_uv_variables(makeutil_document())
    assert not bare, "unguarded uv command variables:\n" + "\n".join(bare)


def test_a_direct_uv_variable_reference_is_reported() -> None:
    """A recipe that names $(UV) directly bypasses the guard and is refused."""
    document = {
        "variables": [],
        "rules": [
            {
                "targets": ["probe"],
                "recipes": [{"text": "$(UV) run pytest"}],
            }
        ],
    }
    assert _bare_uv_commands(document) == ["('probe',): $(UV) run pytest"], (
        "the scanner must report a direct $(UV) command"
    )


def test_a_command_variable_with_a_direct_uv_reference_is_reported() -> None:
    """A guarded-looking recipe cannot hide a bare $(UV) in its variable."""
    document = {
        "variables": [
            {"name": "PYTEST", "raw_value": "$(UV) run pytest", "operator": "="}
        ],
        "rules": [{"targets": ["probe"], "recipes": [{"text": "$(PYTEST)"}]}],
    }
    assert _bare_uv_variables(document) == ["PYTEST = $(UV) run pytest"], (
        "the scanner must report a command variable that bypasses the guard"
    )


def test_the_guard_variable_names_the_launcher_and_worktree() -> None:
    """The routing variables carry the launcher, worktree, and bound."""
    document = makeutil_document()
    guard = _variable(document, "UV_GUARD")
    script = _variable(document, "UV_GUARD_SCRIPT")
    guarded = _variable(document, "GUARDED_UV")
    assert "--worktree" in guard, f"UV_GUARD must name the worktree: {guard}"
    assert "--timeout" in guard, f"UV_GUARD must name the bound: {guard}"
    assert "environment_lock.py" in script, (
        f"UV_GUARD_SCRIPT must name the launcher: {script}"
    )
    assert "$(UV_GUARD)" in guarded, f"GUARDED_UV must compose the guard: {guarded}"
    assert "$(UV)" in guarded, f"GUARDED_UV must still name uv: {guarded}"


def test_clean_removes_the_environment_under_the_guard() -> None:
    """Removing .venv is itself an environment operation."""
    for targets, recipe in _steps(makeutil_document()):
        if "clean" not in targets:
            continue
        assert ".venv" in recipe, f"clean must remove .venv: {recipe}"
        assert GUARD_REFERENCE in recipe, f"clean must take the lock: {recipe}"
        return
    message = "the Makefile must declare a clean target"
    raise AssertionError(message)


_BOOTSTRAP_MODULES = {
    "launcher": GUARD,
    "backend": GUARD_BACKEND,
    "policy": GUARD_POLICY,
}

_SIBLING_IMPORTS = frozenset({
    "scripts",
    "scripts.environment_lock_backend",
    "scripts.environment_lock_policy",
})


def _import_from_facts(node: ast.ImportFrom) -> tuple[set[str], set[str]]:
    """Return the roots and sibling module paths of one ``from`` import."""
    if node.level:
        message = "bootstrap modules must not use relative imports"
        raise AssertionError(message)
    if node.module is None:
        return set(), set()
    root = node.module.split(".", 1)[0]
    siblings = {node.module} if root == "scripts" else set()
    return {root}, siblings


def _import_facts(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return the module roots and the ``scripts`` module paths imported."""
    roots: set[str] = set()
    siblings: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import():
                roots.update(alias.name.split(".", 1)[0] for alias in node.names)
            case ast.ImportFrom():
                node_roots, node_siblings = _import_from_facts(node)
                roots.update(node_roots)
                siblings.update(node_siblings)
    return roots, siblings


def test_the_bootstrap_modules_import_only_the_standard_library() -> None:
    """The launcher and its two helpers cannot depend on the protected environment."""
    for label, path in _BOOTSTRAP_MODULES.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert ast.get_docstring(tree), f"the {label} must document its bootstrap role"
        roots, siblings = _import_facts(tree)
        if label == "launcher":
            unexpected = roots - (_STDLIB_ROOTS | {"scripts"})
            assert not unexpected, (
                f"the launcher imports non-bootstrap modules: {unexpected}"
            )
            assert siblings <= _SIBLING_IMPORTS, (
                f"the launcher imports non-bootstrap scripts: {siblings}"
            )
            continue
        unexpected = roots - _STDLIB_ROOTS
        assert not unexpected, (
            f"the {label} imports non-standard-library modules: {unexpected}"
        )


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


_PROJECT_UV_COMMANDS = (
    "uv run",
    "uv sync",
    "uv venv",
    "uv lock",
    "uv add",
    "uv remove",
)


def test_workflows_wrap_direct_project_uv_commands() -> None:
    """A hosted gate cannot reach the project environment outside the guard."""
    offenders = [
        f"{relative}: {command}"
        for relative in _WORKFLOWS
        for script in _workflow_scripts(ROOT / relative)
        for command in _PROJECT_UV_COMMANDS
        if script_runs_command(script, command)
    ]
    assert not offenders, "unguarded project uv commands in workflows:\n" + "\n".join(
        offenders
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


def test_wheel_verification_uses_a_disposable_environment() -> None:
    """Wheel verification must not create the checkout's project environment."""
    text = (ROOT / ".github/workflows/build-wheels.yml").read_text(encoding="utf-8")
    assert "python -m venv .venv" not in text, (
        "wheel verification must not create the checkout .venv"
    )
    assert ".venv-newest" not in text, (
        "wheel verification must not create a checkout .venv-newest"
    )
    assert "mktemp -d" in text, "wheel verification must use a unique directory"
    assert "trap" in text, "the temporary environment must be cleaned up"
