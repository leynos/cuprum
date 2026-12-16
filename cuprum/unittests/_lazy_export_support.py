"""Fresh-interpreter helpers for the lazy re-export contract tests.

The contract cases need to observe a package root that has not yet had any of
its names read, which only a new process provides. These helpers run one fixed
literal script in such a process and return what it printed.
"""

from __future__ import annotations

import json
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import] - children run fixed literal scripts
import sys
import typing as typ

import cuprum

__all__ = [
    "first_access_matches_in_fresh_process",
    "missing_from_dir_in_fresh_process",
    "run_in_fresh_process",
]


def _package_root() -> pathlib.Path:
    """Return the directory that contains the `cuprum` package.

    Returns
    -------
    pathlib.Path
        The import root of this checkout.
    """
    return pathlib.Path(cuprum.__file__).resolve().parent.parent


def run_in_fresh_process(script: str) -> str:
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

    Raises
    ------
    RuntimeError
        If the child exits non-zero; its stdout and stderr are in the message.
    """
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the child code is a fixed literal
        [sys.executable, "-P", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env={"PYTHONPATH": str(_package_root()), "PATH": "/usr/bin:/bin"},
    )
    if completed.returncode != 0:
        # Raise with the child's stderr in the message: CalledProcessError keeps
        # it on the object, which pytest does not print, so a failing child
        # would otherwise report only an exit status and no reason.
        msg = (
            f"fresh-interpreter check failed (exit {completed.returncode})\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
        raise RuntimeError(msg)
    return completed.stdout.strip()


def first_access_matches_in_fresh_process(name: str, *after: str) -> bool:
    """Read ``cuprum.<name>`` first in a fresh interpreter, then run *after*.

    One helper serves both the re-export and the submodule case: each needs the
    same thing — the attribute read before anything else touches the package —
    and differs only in how it decides whether the value is right. The setup
    lines run *after* the read, so they cannot accidentally import the defining
    module first, which is the whole point of the check.

    Parameters
    ----------
    name : str
        The package attribute to read first.
    *after : str
        Statements run after the read. The last must print a bool.

    Returns
    -------
    bool
        ``True`` when the child printed ``True``.
    """
    body = "".join(f"{line}\n" for line in after)
    stdout = run_in_fresh_process(f"import cuprum\nvalue = cuprum.{name}\n{body}")
    return stdout == "True"


def missing_from_dir_in_fresh_process() -> list[str]:
    """List published names absent from ``dir(cuprum)`` in a fresh interpreter.

    Returns
    -------
    list[str]
        The missing names, empty when ``dir`` advertises the whole surface.
    """
    stdout = run_in_fresh_process(
        "import json\n"
        "import cuprum\n"
        "missing = [n for n in cuprum.__all__ if n not in dir(cuprum)]\n"
        "print(json.dumps(missing))\n"
    )
    return typ.cast("list[str]", json.loads(stdout))
