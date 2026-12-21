"""Shared fixture for the import-time benchmark tests.

The benchmark's sampling and child-process tests both need a minimal import root
holding a ``cuprum`` package whose ``__init__`` is a fixed literal, so the
measurement exercises a controlled tree rather than the real one.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth

__all__ = ["suite_root"]


def suite_root(tmp_path: pth.Path, name: str, source: str) -> pth.Path:
    """Create a minimal import root holding a ``cuprum`` package.

    Parameters
    ----------
    tmp_path : pathlib.Path
        The base directory to create *name* under.
    name : str
        The import-root directory's name.
    source : str
        The text of the package's ``__init__.py``.

    Returns
    -------
    pathlib.Path
        The import root, suitable for ``PYTHONPATH``.
    """
    package = tmp_path / name / "cuprum"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(source, encoding="utf-8")
    return package.parent
