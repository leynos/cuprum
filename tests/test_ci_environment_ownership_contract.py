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

from tests.helpers.makeutil import makeutil_document
from tests.helpers.recipe_read import (
    command_segments,
    recipe_tokens,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = pth.Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "environment_lock.py"
GUARD_BACKEND = ROOT / "scripts" / "environment_lock_backend.py"
GUARD_POLICY = ROOT / "scripts" / "environment_lock_policy.py"
GUARD_REFERENCE = "$(UV_GUARD)"
_ALLOWED_UV_VARIABLES = frozenset({"TOOLS", "UV"})
_STDLIB_ROOTS = frozenset({
    "__future__",
    "argparse",
    "collections",
    "contextlib",
    "dataclasses",
    "errno",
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


def _normalize(recipe: str) -> str:
    """Collapse recipe continuations and Make's leading control characters."""
    return re.sub(r"\\\n[ \t]*", " ", recipe).lstrip("@+-")


def _steps(document: dict[str, typ.Any]) -> cabc.Iterator[tuple[tuple[str, ...], str]]:
    """Yield each rule's targets and one recipe entry's shell text."""
    for rule in typ.cast("list[dict[str, typ.Any]]", document["rules"]):
        targets = tuple(typ.cast("list[str]", rule.get("targets") or []))
        for step in typ.cast("list[dict[str, typ.Any]]", rule.get("recipes") or []):
            yield targets, _normalize(typ.cast("str", step.get("text", "")))


_PREFIX_VARIABLES = frozenset({
    "$(DF12_PYLINT_ENV)",
    "$(DEVELOP_DEV_FAST_ENV)",
    "$(LOCAL_TOOL_ENV)",
    "$(PYLINT_ENV)",
    "$(RUFF_ENV)",
    "$(UV_ENV)",
    "$(UV_RUN_ENV)",
})

_ENVIRONMENT_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _launcher_position(words: cabc.Sequence[str]) -> str:
    """Return the command word after Make environment prefixes."""
    for word in words:
        if word in _PREFIX_VARIABLES or _ENVIRONMENT_ASSIGNMENT.match(word):
            continue
        return word
    return ""


def _unguarded_uv(words: cabc.Sequence[str]) -> bool:
    """Return whether one command segment launches uv without the guard.

    Only the command position counts. A ``uv`` or ``$(UV)`` argument to
    another program is data for that program, so treating it as a launch would
    report ``echo uv`` and miss the fact that nothing runs uv at all.

    Returns
    -------
    bool
        Whether the segment's command position is uv or ``$(UV)``.
    """
    return _launcher_position(words) in {"$(UV)", "uv"}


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
        if name in _ALLOWED_UV_VARIABLES:
            continue
        segments = command_segments(tokens)
        if any(_unguarded_uv(words) for _index, words in segments):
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


def test_a_mixed_command_variable_is_reported() -> None:
    """A guard on one segment cannot exempt another segment."""
    document = {
        "variables": [
            {
                "name": "CHECK",
                "raw_value": ("$(GUARDED_UV) run pytest; $(UV) run pytest"),
                "operator": "=",
            }
        ],
        "rules": [{"targets": ["probe"], "recipes": [{"text": "$(CHECK)"}]}],
    }
    assert _bare_uv_variables(document) == [
        "CHECK = $(GUARDED_UV) run pytest; $(UV) run pytest"
    ], "the scanner must check every command segment in a variable"


def test_a_fully_guarded_command_variable_is_accepted() -> None:
    """Every segment carrying the guard is accepted."""
    document = {
        "variables": [
            {
                "name": "CHECK",
                "raw_value": ("$(GUARDED_UV) run pytest; $(GUARDED_UV) run pytest"),
                "operator": "=",
            }
        ],
        "rules": [{"targets": ["probe"], "recipes": [{"text": "$(CHECK)"}]}],
    }
    assert not _bare_uv_variables(document), (
        "a fully guarded command variable must be accepted"
    )


def test_a_uv_argument_to_another_command_is_not_a_launch() -> None:
    """An argument that happens to name uv does not run it."""
    document = {
        "variables": [],
        "rules": [
            {
                "targets": ["probe"],
                "recipes": [{"text": "echo uv run pytest"}],
            }
        ],
    }
    assert not _bare_uv_commands(document), (
        "a uv argument to echo must not be reported as a launch"
    )


def test_a_guard_argument_is_not_a_launcher_position() -> None:
    """The guard must occupy the command position, not merely appear."""
    document = {
        "variables": [],
        "rules": [
            {
                "targets": ["probe"],
                "recipes": [{"text": "echo $(GUARDED_UV); $(UV) run pytest"}],
            }
        ],
    }
    assert _bare_uv_commands(document) == [
        "('probe',): echo $(GUARDED_UV); $(UV) run pytest"
    ], "only the unguarded uv launch, not the guard argument, must be reported"


def test_the_guard_interpreter_is_resolved_outside_the_project_environment() -> None:
    """The launcher must not run from the .venv it is about to remove."""
    document = makeutil_document()
    guard_path = _variable(document, "UV_GUARD_PATH")
    python = _variable(document, "UV_GUARD_PYTHON")
    assert ".venv" in guard_path, f"UV_GUARD_PATH must exclude .venv: {guard_path}"
    assert "grep" in guard_path, f"UV_GUARD_PATH must filter: {guard_path}"
    assert "UV_GUARD_PATH" in python, (
        f"UV_GUARD_PYTHON must search the filtered path: {python}"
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


def test_boundary_parity_runs_cargo_under_the_environment_guard() -> None:
    """The parity tests launch the project interpreter, so the run is guarded."""
    for targets, recipe in _steps(makeutil_document()):
        if "test-boundary-parity" not in targets:
            continue
        assert "$(UV_GUARD) $(CARGO) test" in recipe, (
            f"the parity Cargo run must take the lock: {recipe}"
        )
        return
    message = "the Makefile must declare a test-boundary-parity target"
    raise AssertionError(message)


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
    if root != "scripts":
        return {root}, set()
    if node.module != "scripts":
        return {root}, {node.module}
    return {root}, {f"scripts.{alias.name}" for alias in node.names}


def _import_facts(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return the module roots and the full ``scripts`` module paths imported."""
    roots: set[str] = set()
    siblings: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import():
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    roots.add(root)
                    if root == "scripts":
                        siblings.add(alias.name)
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


def test_the_bootstrap_contract_accepts_the_policy_import() -> None:
    """A permitted sibling imported from the namespace is accepted."""
    tree = ast.parse("from scripts import environment_lock_backend\n")
    _roots, siblings = _import_facts(tree)
    assert siblings <= _SIBLING_IMPORTS, (
        f"a permitted sibling must be accepted: {siblings}"
    )


def test_the_bootstrap_contract_rejects_an_unlisted_from_import() -> None:
    """A sibling named in a from-import must resolve to its full path."""
    tree = ast.parse("from scripts import unrelated\n")
    _roots, siblings = _import_facts(tree)
    assert siblings == {"scripts.unrelated"}, (
        f"the full imported path must be recorded, got {siblings}"
    )
    assert not siblings <= _SIBLING_IMPORTS, "an unlisted sibling must be refused"


def test_the_bootstrap_contract_rejects_an_unlisted_module_import() -> None:
    """A dotted import must record the complete sibling module path."""
    tree = ast.parse("import scripts.unrelated\n")
    _roots, siblings = _import_facts(tree)
    assert siblings == {"scripts.unrelated"}, (
        f"the dotted module path must be recorded, got {siblings}"
    )
    assert not siblings <= _SIBLING_IMPORTS, "an unlisted module must be refused"
