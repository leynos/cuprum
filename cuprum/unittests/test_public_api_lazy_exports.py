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
import typing as typ

import pytest

import cuprum
from cuprum._exports import EXPORT_GROUPS, HOME_BY_NAME, SUBMODULES
from cuprum.unittests._lazy_export_support import (
    first_access_matches_in_fresh_process,
    missing_from_dir_in_fresh_process,
    run_in_fresh_process,
)


def test_declared_all_matches_the_export_table() -> None:
    """``__all__`` and the export table name the same published names."""
    declared = set(cuprum.__all__)

    assert declared == set(HOME_BY_NAME) | set(SUBMODULES), (
        "__all__, EXPORT_GROUPS and SUBMODULES must agree; the symmetric "
        f"difference is {sorted(declared ^ (set(HOME_BY_NAME) | set(SUBMODULES)))}"
    )
    assert len(cuprum.__all__) == len(declared), "__all__ must not repeat a name"
    # HOME_BY_NAME is a comprehension, so a name in two groups would silently
    # take the later home. Compare the flattened list against the mapping to
    # catch both a duplicate and an overlap between a re-export and a submodule.
    flattened = [name for names in EXPORT_GROUPS.values() for name in names]
    duplicates = sorted({n for n in flattened if flattened.count(n) > 1})
    assert duplicates == [], (
        f"a name must appear in exactly one EXPORT_GROUPS entry, repeated: {duplicates}"
    )
    assert not (set(HOME_BY_NAME) & set(SUBMODULES)), (
        "a name cannot be both a re-export and a submodule: "
        f"{sorted(set(HOME_BY_NAME) & set(SUBMODULES))}"
    )


@pytest.mark.parametrize("name", sorted(HOME_BY_NAME))
def test_every_reexport_resolves_to_its_defining_object(name: str) -> None:
    """A re-export is the defining module's object, not a copy of it."""
    module = importlib.import_module(HOME_BY_NAME[name])

    assert getattr(cuprum, name) is getattr(module, name), (
        f"cuprum.{name} must be {HOME_BY_NAME[name]}.{name}; a different object "
        "would break identity comparisons callers already rely on"
    )


@pytest.mark.parametrize("name", sorted(HOME_BY_NAME))
def test_first_access_to_an_export_matches_its_defining_object(name: str) -> None:
    """First access to one export resolves correctly in a fresh interpreter.

    Each name gets its own child process. A single child reading all of them
    would not isolate first access: two exports can share a home, so an earlier
    lookup can import the module a later one needs, and the later lookup would
    then pass without exercising ``__getattr__`` at all. Here ``cuprum.<name>``
    is the first thing the child reads, and the comparison runs afterwards.
    """
    resolved = first_access_matches_in_fresh_process(
        name,
        "import importlib",
        f"home = importlib.import_module({HOME_BY_NAME[name]!r})",
        f"print(value is getattr(home, {name!r}))",
    )

    assert resolved is True, (
        f"cuprum.{name} must be {HOME_BY_NAME[name]}.{name} on first access in a "
        "fresh interpreter"
    )


def test_representative_import_orders_agree() -> None:
    """Reaching the surface in different orders yields the same objects.

    Which module a lookup imports first depends on the order a caller touches
    the names, so the facade must not depend on it. Each order runs in its own
    child and reports the identity outcome for the whole surface.
    """
    orders = (
        ("Program", "ProgramCatalogue", "sh"),
        ("sh", "Program", "ProgramCatalogue"),
        ("ProgramCatalogue", "sh", "Program"),
    )
    for order in orders:
        script = (
            "import json\n"
            "import cuprum\n"
            "import importlib\n"
            "from cuprum._exports import EXPORT_GROUPS, HOME_BY_NAME, SUBMODULES\n"
            f"order = {order!r}\n"
            "bad = []\n"
            "for name in order:\n"
            "    value = getattr(cuprum, name)\n"
            "    if name in SUBMODULES:\n"
            "        expected = importlib.import_module(SUBMODULES[name])\n"
            "    else:\n"
            "        expected = getattr(\n"
            "            importlib.import_module(HOME_BY_NAME[name]), name\n"
            "        )\n"
            "    if value is not expected:\n"
            "        bad.append(name)\n"
            "print(json.dumps(bad))\n"
        )
        bad = typ.cast("list[str]", json.loads(run_in_fresh_process(script)))
        assert bad == [], f"order {order} resolved {bad} to the wrong object"


def test_a_star_import_exposes_the_published_surface() -> None:
    """``from cuprum import *`` binds exactly ``__all__``, resolved lazily.

    A star import is the one operation that reads the whole surface at once, so
    it is where a name declared in ``__all__`` but missing from the resolution
    table would fail rather than merely look absent.
    """
    # The star import runs at module level so no `exec` is needed. Everything
    # else is imported afterwards, and only names the star import bound are
    # kept, so the helper imports cannot mask a missing published name.
    script = (
        "from cuprum import *  # noqa: F403\n"
        "namespace = dict(globals())\n"
        "import json\n"
        "import cuprum\n"
        "bound = {k for k in namespace if not k.startswith('__')"
        " and k not in {'json', 'cuprum'}}\n"
        "missing = [n for n in cuprum.__all__ if n not in bound]\n"
        "extra = [n for n in bound if n not in cuprum.__all__]\n"
        "print(json.dumps({'missing': missing, 'extra': extra}))\n"
    )

    result = typ.cast("dict[str, list[str]]", json.loads(run_in_fresh_process(script)))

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
    resolved = first_access_matches_in_fresh_process(
        name, f"print(value.__name__ == 'cuprum.{name}')"
    )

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
    assert missing_from_dir_in_fresh_process() == [], (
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

    assert set(declared) == set(cuprum.__all__), (
        "the TYPE_CHECKING block must declare exactly the published names; the "
        f"symmetric difference is {sorted(set(declared) ^ set(cuprum.__all__))}"
    )
    # A name can be declared from the wrong module and still satisfy the check
    # above, which would make `ty` infer a type the runtime never returns.
    wrong_home = {
        name: home
        for name, home in declared.items()
        if name in HOME_BY_NAME and home != HOME_BY_NAME[name]
    }
    wrong_submodule = {
        name: home
        for name, home in declared.items()
        if name in SUBMODULES and home != SUBMODULES[name]
    }
    wrong_home.update(wrong_submodule)
    assert wrong_home == {}, (
        "a TYPE_CHECKING import must name the module the runtime resolves: "
        f"{wrong_home}"
    )


def _type_checking_imports(tree: ast.Module) -> dict[str, str]:
    """Collect what a module's ``if TYPE_CHECKING:`` blocks import.

    Returns
    -------
    dict[str, str]
        Each bound name mapped to the module it is imported from, so a name
        declared from the wrong module is visible rather than only its presence.
    """
    guards = [
        node
        for node in tree.body
        if isinstance(node, ast.If) and _is_type_checking_guard(node)
    ]
    # `from . import sh as sh` reports `module=None, level=1` and binds a
    # submodule, so its home is `<package>.<name>`; an absolute import names its
    # module directly. A relative import with a module part is not used here, so
    # anything without a module name is treated as a submodule binding.
    homes: dict[str, str] = {}
    for guard in guards:
        for statement in guard.body:
            if not isinstance(statement, ast.ImportFrom):
                continue
            for alias in statement.names:
                bound = alias.asname or alias.name
                if statement.level and statement.module is None:
                    homes[bound] = f"cuprum.{alias.name}"
                elif statement.module is not None:
                    homes[bound] = statement.module
    return homes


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


def test_bare_import_loads_no_defining_module() -> None:
    """Importing the package alone must load none of the modules it publishes.

    This is the mechanism the change exists for, asserted as import *state*
    rather than as a duration. Checking only ``cuprum.sh`` would pass for a
    facade that eagerly imported ``cuprum.catalogue`` or another defining
    module while leaving ``cuprum.sh`` out, which is most of the cost back.
    """
    homes = sorted({*HOME_BY_NAME.values(), *SUBMODULES.values()})
    script = (
        "import json\n"
        "import sys\n"
        "before = set(sys.modules)\n"
        "import cuprum\n"
        f"homes = {homes!r}\n"
        "loaded = sorted(m for m in homes if m in sys.modules and m not in before)\n"
        "print(json.dumps(loaded))\n"
    )
    stdout = run_in_fresh_process(script)

    loaded = typ.cast("list[str]", json.loads(stdout))

    assert loaded == [], (
        f"a bare `import cuprum` must not import a module it publishes; loaded {loaded}"
    )
