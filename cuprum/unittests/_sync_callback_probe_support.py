"""Run synchronous callback probes with isolated process ownership and a deadline."""

from __future__ import annotations

import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed interpreter probes without a shell.
import sys
import typing as typ
from pathlib import Path

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def run_isolated_sync_probe(
    script: str,
    arguments: cabc.Sequence[str],
    *,
    warning_policy: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a callback probe under an external deadline with process-group cleanup.

    Parameters
    ----------
    script : str
        Fixed Python source executed in a fresh interpreter.
    arguments : collections.abc.Sequence[str]
        Positional arguments passed after the probe source.
    warning_policy : str | None, default=None
        Optional Python ``-W`` policy for this child interpreter.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The exited child's status and captured text streams. The child has
        been reaped. Probe-specific descendant and thread assertions belong
        to the script, which must release its resources before exiting.

    Raises
    ------
    pytest.fail.Exception
        If the seven-second deadline expires. The owned process group is
        killed and the child reaped before this failure is raised.
    OSError
        If the probe cannot be started or its process group cannot be stopped.
    """  # ruff: ignore[docstring-extraneous-exception] - subprocess and pytest.fail propagate the documented errors.
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        part
        for part in (str(Path(__file__).parents[2]), environment.get("PYTHONPATH", ""))
        if part
    )
    argv = [sys.executable]
    if warning_policy is not None:
        argv.extend(("-W", warning_policy))
    argv.extend(("-c", script, *arguments))
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and literal probe source.
        argv,
        env=environment,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=7.0)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate(timeout=2.0)
            pytest.fail(
                "the isolated synchronous callback probe exceeded "
                "its external deadline; "
                f"stdout={stdout!r}; stderr={stderr!r}"
            )
    assert process.returncode is not None, "the isolated probe must have been reaped"
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
