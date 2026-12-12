"""Keep every project-environment command inside the ownership model.

The Makefile contract is read from the parsed document rather than by a
substring search, so a command hidden inside a variable, a commented-out line,
or a continuation cannot satisfy it. The workflow contract reads the `run`
scripts that actually execute. The bootstrap import contract lives in
`tests/test_ci_environment_bootstrap_contract.py`.
"""

from __future__ import annotations

import re
import typing as typ

import pytest

from tests.helpers.makeutil import makeutil_document
from tests.helpers.recipe_read import (
    command_segments,
    recipe_tokens,
)
from tests.helpers.workflow_shell import env_program_index

if typ.TYPE_CHECKING:
    import collections.abc as cabc

GUARD_REFERENCE = "$(UV_GUARD)"
_ALLOWED_UV_VARIABLES = frozenset({"TOOLS", "UV"})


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
    "$(MODERN_STABLE_CARGO_ENV)",
    "$(PYLINT_ENV)",
    "$(RUFF_ENV)",
    "$(UV_ENV)",
    "$(UV_RUN_ENV)",
})

_ENVIRONMENT_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _launcher_position(words: cabc.Sequence[str]) -> str:
    """Return the command word after Make environment prefixes."""
    index = 0
    while index < len(words) and (
        words[index] in _PREFIX_VARIABLES or _ENVIRONMENT_ASSIGNMENT.match(words[index])
    ):
        index += 1
    index = env_program_index(words, index)
    return words[index] if index < len(words) else ""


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


def _recipe_for(document: dict[str, typ.Any], target: str) -> list[str]:
    """Return every recipe entry declared for one Make target."""
    return [recipe for targets, recipe in _steps(document) if target in targets]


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


def test_the_release_build_runs_the_project_interpreter_under_the_guard() -> None:
    """A release build with an activated .venv must hold the worktree lock."""
    recipes = _recipe_for(makeutil_document(), "build-release")
    assert recipes, "the Makefile must declare a build-release recipe"
    assert recipes[0].startswith(f"{GUARD_REFERENCE} python -m build"), (
        f"build-release must run python -m build under the guard: {recipes[0]!r}"
    )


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


@pytest.mark.parametrize(
    "recipe",
    [
        "env UV_PYTHON=3.13 $(UV) sync",
        "env -u RUSTC $(UV) sync",
        "env -- UV_PYTHON=3.13 $(UV) sync",
        "$(MODERN_STABLE_CARGO_ENV) $(UV) sync",
    ],
)
def test_an_env_wrapped_uv_command_is_reported(recipe: str) -> None:
    """An env wrapper must not hide an unguarded uv launch."""
    document = {
        "variables": [],
        "rules": [{"targets": ["probe"], "recipes": [{"text": recipe}]}],
    }
    assert _bare_uv_commands(document) == [f"('probe',): {recipe}"], (
        f"the unguarded uv command behind env must be reported: {recipe}"
    )


def test_an_unknown_env_option_is_refused() -> None:
    """An env option the scan cannot parse must not hide the launcher."""
    document = {
        "variables": [],
        "rules": [{"targets": ["probe"], "recipes": [{"text": "env -Q $(UV) sync"}]}],
    }
    with pytest.raises(ValueError, match=r"unsupported env option"):
        _bare_uv_commands(document)


def test_a_modern_stable_command_variable_is_reported() -> None:
    """A command variable behind the modern-stable prefix still runs uv."""
    document = {
        "variables": [
            {
                "name": "CHECK",
                "raw_value": "$(MODERN_STABLE_CARGO_ENV) $(UV) sync",
                "operator": "=",
            }
        ],
        "rules": [{"targets": ["probe"], "recipes": [{"text": "$(CHECK)"}]}],
    }
    assert _bare_uv_variables(document) == [
        "CHECK = $(MODERN_STABLE_CARGO_ENV) $(UV) sync"
    ], "the scanner must look past the modern-stable prefix"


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
    excludes = _variable(document, "UV_GUARD_EXCLUDES")
    win_curdir = _variable(document, "UV_GUARD_WIN_CURDIR")
    python = _variable(document, "UV_GUARD_PYTHON")
    assert ".venv" in excludes, f"UV_GUARD_EXCLUDES must name .venv: {excludes}"
    assert "grep" in guard_path, f"UV_GUARD_PATH must filter: {guard_path}"
    assert "cygpath" in win_curdir, (
        f"UV_GUARD_WIN_CURDIR must resolve the Git Bash path: {win_curdir}"
    )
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
    """The interpreter probe and the Cargo run share one ownership period."""
    document = makeutil_document()
    script = _variable(document, "BOUNDARY_PARITY_SCRIPT")
    assert "$(CARGO) test" in script, (
        f"the parity Cargo run must be in the guarded script: {script}"
    )
    assert "$(UV_GUARD)" not in script, (
        f"the guarded script must not re-acquire the lock: {script}"
    )
    assert "$(UV) run --no-sync" in script, (
        f"the interpreter probe must use the held lock's uv: {script}"
    )
    group_guard = _variable(document, "UV_GROUP_GUARD")
    assert "--grouped" in group_guard, (
        f"grouped recipes must validate the inherited environment: {group_guard}"
    )
    for targets, recipe in _steps(document):
        if "test-boundary-parity" not in targets:
            continue
        assert "$(UV_GROUP_GUARD) sh -c" in recipe, (
            f"the parity script must run under one validated lock: {recipe}"
        )
        assert "$(call shell_quote,$(BOUNDARY_PARITY_SCRIPT))" in recipe, (
            f"the parity recipe must run the guarded script: {recipe}"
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
