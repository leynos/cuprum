"""Executable shim for the per-run Linux supervisor.

The host runs this file by path, with ``-I -S``, in a fresh interpreter. The shim
registers a stub ``cuprum`` package whose search path is this directory and
then imports ``cuprum._supervisor_runtime``. Registering the stub before the
import is what keeps ``cuprum/__init__.py`` from running: the supervisor needs
only the standard library, and importing the whole package would add hundreds
of milliseconds to every supervised spawn.

Importing this file as ``cuprum._supervise`` works too. The stub is then
already the real package, so ``setdefault`` leaves it alone.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path


def _install_package_stub() -> None:
    """Expose this directory as ``cuprum`` without running its initializer."""
    package = types.ModuleType("cuprum")
    package.__path__ = [str(Path(__file__).resolve().parent)]
    package.__package__ = "cuprum"
    sys.modules.setdefault("cuprum", package)


def main(argv: list[str] | None = None) -> int:
    """Load the supervisor runtime and run it.

    Parameters
    ----------
    argv : list[str] | None, optional
        Arguments the runtime should parse; ``None`` uses ``sys.argv[1:]``.

    Returns
    -------
    int
        The runtime's process status.
    """
    _install_package_stub()
    from cuprum._supervisor_runtime import main as runtime_main

    return runtime_main(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    raise SystemExit(main())
