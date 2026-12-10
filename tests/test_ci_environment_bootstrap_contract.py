"""Keep the environment guard's bootstrap imports standard-library only.

The launcher, its policy, its lock backend, its Windows job helper, and its
supervision module load before the project environment they protect exists.
This module parses their import statements and refuses any project or
third-party dependency, while allowing the narrow repository-owned ``scripts``
namespace for the launcher and the supervisor. It also proves that a
from-import and a dotted import record the complete sibling path, so an
unlisted module cannot hide behind the namespace.
"""

from __future__ import annotations

import ast
import pathlib as pth

ROOT = pth.Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "environment_lock.py"
GUARD_BACKEND = ROOT / "scripts" / "environment_lock_backend.py"
GUARD_POLICY = ROOT / "scripts" / "environment_lock_policy.py"
GUARD_WINDOWS = ROOT / "scripts" / "environment_lock_windows.py"
GUARD_SUPERVISE = ROOT / "scripts" / "environment_lock_supervise.py"
GUARD_REQUEST = ROOT / "scripts" / "environment_lock_request.py"
GUARD_EXECUTION = ROOT / "scripts" / "environment_lock_execution.py"
GUARD_WIN32 = ROOT / "scripts" / "environment_lock_win32.py"
GUARD_MARKER = ROOT / "scripts" / "environment_lock_marker.py"
GUARD_HOLDER = ROOT / "scripts" / "environment_lock_holder.py"

_STDLIB_ROOTS = frozenset({
    "__future__",
    "argparse",
    "collections",
    "contextlib",
    "ctypes",
    "dataclasses",
    "enum",
    "errno",
    "fcntl",
    "importlib",
    "math",
    "msvcrt",
    "os",
    "pathlib",
    "signal",
    "subprocess",
    "sys",
    "time",
    "typing",
})

_BOOTSTRAP_MODULES = {
    "launcher": GUARD,
    "backend": GUARD_BACKEND,
    "policy": GUARD_POLICY,
    "windows": GUARD_WINDOWS,
    "supervisor": GUARD_SUPERVISE,
    "request": GUARD_REQUEST,
    "execution": GUARD_EXECUTION,
    "win32": GUARD_WIN32,
    "marker": GUARD_MARKER,
    "holder": GUARD_HOLDER,
}

_SIBLING_IMPORTS = frozenset({
    "scripts",
    "scripts.environment_lock_backend",
    "scripts.environment_lock_execution",
    "scripts.environment_lock_holder",
    "scripts.environment_lock_marker",
    "scripts.environment_lock_request",
    "scripts.environment_lock_policy",
    "scripts.environment_lock_supervise",
    "scripts.environment_lock_win32",
    "scripts.environment_lock_windows",
})

_SIBLING_MODULES = frozenset({
    "backend",
    "execution",
    "launcher",
    "marker",
    "policy",
    "supervisor",
    "windows",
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
    """The launcher and its helpers cannot depend on the protected environment."""
    for label, path in _BOOTSTRAP_MODULES.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert ast.get_docstring(tree), f"the {label} must document its bootstrap role"
        roots, siblings = _import_facts(tree)
        if label in _SIBLING_MODULES:
            unexpected = roots - (_STDLIB_ROOTS | {"scripts"})
            assert not unexpected, (
                f"the {label} imports non-bootstrap modules: {unexpected}"
            )
            assert siblings <= _SIBLING_IMPORTS, (
                f"the {label} imports non-bootstrap scripts: {siblings}"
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
