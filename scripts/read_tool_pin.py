#!/usr/bin/env -S uv run python
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Print one canonical tool pin from ``pyproject.toml`` using the stdlib.

The Makefile needs Ruff's release when a Ruff recipe expands. Reading the
manifest here, through the same exact-requirement parser the synchronization
gate uses, keeps the dev group the single source of truth without invoking uv
or syncing an environment during Make expansion. The host interpreter selected
for the environment guard runs this standard-library-only script, which needs
Python 3.11 or later for :mod:`tomllib`.

Usage::

    python3 scripts/read_tool_pin.py --root . ruff
"""

from __future__ import annotations

import argparse
import pathlib as pth
import sys
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: The smallest host interpreter that can parse TOML through ``tomllib``.
MINIMUM_PYTHON: typ.Final[tuple[int, int]] = (3, 11)

# The script runs both as ``python3 scripts/read_tool_pin.py`` and as
# ``scripts.read_tool_pin`` from tests. Adding the repository root makes the
# namespace-package sibling imports resolve in both cases.
_REPOSITORY_ROOT = pth.Path(__file__).resolve().parent.parent
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))


def _version_error() -> str | None:
    """Return a diagnostic when this interpreter cannot import ``tomllib``."""
    if sys.version_info[:2] >= MINIMUM_PYTHON:
        return None
    required = ".".join(str(part) for part in MINIMUM_PYTHON)
    actual = ".".join(str(part) for part in sys.version_info[:3])
    return (
        f"error: reading pyproject.toml requires Python {required} or later, "
        f"but the selected host interpreter is {actual} ({sys.executable}); "
        "set UV_GUARD_PYTHON to a suitable python3"
    )


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Print one tool's canonical version, or a named error on failure.

    Parameters
    ----------
    argv : collections.abc.Sequence of str, optional
        Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns
    -------
    int
        Zero when the pin was printed, one when it could not be read.
    """
    unsupported = _version_error()
    if unsupported is not None:
        print(unsupported, file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tool", help="canonical tool name, such as ruff")
    parser.add_argument(
        "--root",
        type=pth.Path,
        default=pth.Path.cwd(),
        help="repository root holding pyproject.toml",
    )
    arguments = parser.parse_args(argv)
    # Imported only after the interpreter check: ``tool_pins`` imports
    # ``tomllib``, which is absent from Python 3.10 and earlier.
    from scripts.tool_pins import PinError, canonical_pin

    try:
        version = canonical_pin(arguments.root, arguments.tool)
    except PinError as error:
        print(f"error: cannot read the {arguments.tool} pin: {error}", file=sys.stderr)
        return 1
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
