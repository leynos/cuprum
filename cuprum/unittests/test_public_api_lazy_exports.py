"""Contract tests for the package root's lazy re-exports.

`cuprum/__init__.py` resolves its public names on first access instead of
importing them eagerly, so `import cuprum` no longer drags the whole public
surface into a one-shot process. The behaviour that a lazy facade can silently
lose is not "does the name exist" — a stale `__all__` would still pass a
presence check — but *identity*: the object a caller reaches through the
package root must be the one its defining module defines, and a name the
package does not publish must fail as an `AttributeError` the way an ordinary
module would.

These tests cover the lazy resolution itself, in this process. The fresh-process
cost it removes is measured by `benchmarks/import_time_benchmark.py`; a timing
assertion here would be flaky on the shared host this project is developed on
and would not prove the mechanism anyway.
"""

from __future__ import annotations

import ast
import importlib
import json
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import] - children run fixed literal scripts
import sys
import typing as typ

import pytest

import cuprum
from cuprum._exports import HOME_BY_NAME, SUBMODULES


def test_declared_all_matches_the_export_table() -> None:
    """``__all__`` and the export table name the same published names."""
    declared = set(cuprum.__all__)

    assert declared == set(HOME_BY_NAME) | set(SUBMODULES), (
        "__all__, EXPORT_GROUPS and SUBMODULES must agree; the symmetric "
        f"difference is {sorted(declared ^ (set(HOME_BY_NAME) | set(SUBMODULES)))}"
    )
    assert len(cuprum.__all__) == len(declared), "__all__ must not repeat a name"


@pytest.mark.parametrize("name", sorted(HOME_BY_NAME))
def test_every_reexport_resolves_to_its_defining_object(name: str) -> None:
    """A re-export is the defining module's object, not a copy of it."""
    module = importlib.import_module(HOME_BY_NAME[name])

    assert getattr(cuprum, name) is getattr(module, name), (
        f"cuprum.{name} must be {HOME_BY_NAME[name]}.{name}; a different object "
        "would break identity comparisons callers already rely on"
    )


def test_first_access_to_every_export_matches_the_defining_object() -> None:
    """First access to each export resolves correctly in a fresh interpreter.

    The in-process identity test above imports the defining module first, which
    binds its name on the package and would let a facade that resolved the wrong
    object pass. This case reads every export in a fresh interpreter before
    anything imports the defining modules, so it exercises the first-access path
    itself: ``cuprum.<name> is <home>.<name>`` for the whole surface, in one
    child process.
    """
    script = (
        "import json\n"
        "import cuprum\n"
        "from cuprum._exports import HOME_BY_NAME\n"
        "import importlib\n"
        "mismatched = []\n"
        "for name, home in HOME_BY_NAME.items():\n"
        "    value = getattr(cuprum, name)\n"
        "    module = importlib.import_module(home)\n"
        "    if value is not getattr(module, name):\n"
        "        mismatched.append(name)\n"
        "print(json.dumps(mismatched))\n"
    )

    mismatched = typ.cast("list[str]", json.loads(_run_in_fresh_process(script)))

    assert mismatched == [], (
        "every export must be its defining module's object on first access in a "
        f"fresh interpreter; mismatched: {mismatched}"
    )


def test_a_star_import_exposes_the_published_surface() -> None:
    """``from cuprum import *`` binds exactly ``__all__``, resolved lazily.

    A star import is the one operation that reads the whole surface at once, so
    it is where a name declared in ``__all__`` but missing from the resolution
    table would fail rather than merely look absent.
    """
    script = (
        "import json\n"
        "namespace = {}\n"
        "exec('from cuprum import *', namespace)\n"
        "import cuprum\n"
        "missing = [n for n in cuprum.__all__ if n not in namespace]\n"
        "extra = [n for n in namespace if not n.startswith('__')"
        " and n not in cuprum.__all__]\n"
        "print(json.dumps({'missing': missing, 'extra': extra}))\n"
    )

    result = typ.cast("dict[str, list[str]]", json.loads(_run_in_fresh_process(script)))

    assert result["missing"] == [], (
        f"a star import must bind every published name; missing: {result['missing']}"
    )
    assert result["extra"] == [], (
        f"a star import must bind nothing else; extra: {result['extra']}"
    )


@pytest.mark.parametrize("name", sorted(SUBMODULES))
def test_every_submodule_resolves_to_the_module_itself(name: str) -> None:
    """A published submodule resolves to the module the lazy branch imports.

    The first package-attribute lookup must happen *before* the expected module
    is imported: importing it first would bind the submodule on the package as a
    side effect, and a facade that lacked the submodule branch entirely would
    then pass. So the attribute is read in a fresh interpreter first, and the
    identity assertion runs afterwards in this one.
    """
    resolved = _submodule_identity_in_fresh_process(name)

    expected = importlib.import_module(SUBMODULES[name])

    assert getattr(cuprum, name) is expected, (
        f"cuprum.{name} must be the {SUBMODULES[name]} module itself"
    )
    assert resolved is True, (
        f"a fresh `import cuprum` followed by `cuprum.{name}` must yield the "
        f"{SUBMODULES[name]} module without importing it first"
    )


def test_resolution_is_cached_in_the_module_globals() -> None:
    """A resolved name is bound, so the second lookup skips ``__getattr__``.

    The cache is what keeps a lazy facade free at the call site. It is observed
    through ``vars(cuprum)`` rather than by timing, so the test states the
    mechanism instead of measuring it.
    """
    name = "ECHO"
    vars(cuprum).pop(name, None)
    assert name not in vars(cuprum), "the name must start unresolved"

    resolved = cuprum.ECHO

    assert vars(cuprum)[name] is resolved, (
        "the first access must cache the object in the module globals"
    )


def test_an_unpublished_name_raises_attribute_error() -> None:
    """A name the package does not publish fails like any other attribute."""
    with pytest.raises(AttributeError, match="has no attribute 'definitely_not_here'"):
        _ = cuprum.definitely_not_here


def test_an_unpublished_name_is_absent_from_hasattr_and_dir() -> None:
    """``hasattr`` and ``dir`` see the published surface and nothing more."""
    assert not hasattr(cuprum, "definitely_not_here"), (
        "a lazy module must not answer True for an unpublished name"
    )
    advertised = set(dir(cuprum))
    assert "definitely_not_here" not in advertised, (
        "dir(cuprum) must not advertise an unpublished name"
    )
    # Read in a fresh interpreter: this suite imports `cuprum.sh` elsewhere, and
    # a bound submodule would make the check pass without `__dir__` naming it.
    # A bare import is the only state in which "advertised but not yet bound" is
    # the property actually under test.
    assert _missing_from_dir_in_fresh_process() == [], (
        "dir(cuprum) must advertise every published name in a fresh interpreter"
    )


def test_type_checking_block_matches_the_export_table() -> None:
    """The names static checkers read are the names the table publishes.

    A name added to ``__all__`` and resolved at run time but omitted from the
    ``if TYPE_CHECKING:`` block is invisible to ``ty``, ``pyright`` and an IDE's
    completion, and the omission has no runtime symptom. Reading the module's
    source is the only way to see it.
    """
    import inspect

    source = inspect.getsource(cuprum)
    declared = _type_checking_imports(ast.parse(source))

    assert declared == set(cuprum.__all__), (
        "the TYPE_CHECKING block must declare exactly the published names; the "
        f"symmetric difference is {sorted(declared ^ set(cuprum.__all__))}"
    )


def _type_checking_imports(tree: ast.Module) -> set[str]:
    """Collect the names a module's ``if TYPE_CHECKING:`` blocks import.

    Returns
    -------
    set[str]
        The names bound in every ``TYPE_CHECKING`` block, by the alias a caller
        would import.
    """
    guards = [
        node
        for node in tree.body
        if isinstance(node, ast.If) and _is_type_checking_guard(node)
    ]
    return {
        alias.asname or alias.name
        for guard in guards
        for statement in guard.body
        if isinstance(statement, ast.ImportFrom)
        for alias in statement.names
    }


def _is_type_checking_guard(node: ast.AST) -> bool:
    """Report whether *node* is an ``if TYPE_CHECKING:`` statement.

    Returns
    -------
    bool
        ``True`` when the node tests ``typ.TYPE_CHECKING``.
    """
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Attribute)
        and node.test.attr == "TYPE_CHECKING"
    )


def test_bare_import_does_not_load_the_command_facade() -> None:
    """Importing the package alone must not import ``cuprum.sh``.

    This is the mechanism the change exists for, asserted as import *state*
    rather than as a duration: a fresh interpreter that only does ``import
    cuprum`` must not have pulled the command facade into ``sys.modules``.
    """
    stdout = _run_in_fresh_process(
        "import sys\n"
        "import cuprum\n"
        "loaded = 'cuprum.sh' in sys.modules\n"
        "print(loaded)\n"
    )

    assert stdout == "False", (
        f"a bare `import cuprum` must not import cuprum.sh, got {stdout!r}"
    )


def _package_root() -> pathlib.Path:
    """Return the directory that contains the `cuprum` package.

    Returns
    -------
    pathlib.Path
        The import root of this checkout.
    """
    return pathlib.Path(cuprum.__file__).resolve().parent.parent


def _run_in_fresh_process(script: str) -> str:
    """Run *script* in a fresh interpreter and return its stripped stdout.

    Every fresh-process check shares the same isolated invocation: ``-P`` keeps
    the current directory off the path, ``PYTHONPATH`` points at this checkout,
    and only a minimal ``PATH`` is set. Pass a fixed literal script; one printed
    line comes back.

    Parameters
    ----------
    script : str
        A fixed, self-contained Python program.

    Returns
    -------
    str
        The child's standard output, stripped of the trailing newline.
    """
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the child code is a fixed literal
        [sys.executable, "-P", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env={"PYTHONPATH": str(_package_root()), "PATH": "/usr/bin:/bin"},
    )
    return completed.stdout.strip()


def _missing_from_dir_in_fresh_process() -> list[str]:
    """List published names absent from ``dir(cuprum)`` in a fresh interpreter.

    Returns
    -------
    list[str]
        The missing names, empty when ``dir`` advertises the whole surface.
    """
    stdout = _run_in_fresh_process(
        "import json\n"
        "import cuprum\n"
        "missing = [n for n in cuprum.__all__ if n not in dir(cuprum)]\n"
        "print(json.dumps(missing))\n"
    )
    return typ.cast("list[str]", json.loads(stdout))


def _submodule_identity_in_fresh_process(name: str) -> bool:
    """Resolve ``cuprum.<name>`` first in a fresh interpreter and compare.

    Returns
    -------
    bool
        ``True`` when the first attribute access yields the module itself.
    """
    stdout = _run_in_fresh_process(
        "import cuprum\n"
        f"value = cuprum.{name}\n"
        f"print(value.__name__ == 'cuprum.{name}')\n"
    )
    return stdout == "True"
