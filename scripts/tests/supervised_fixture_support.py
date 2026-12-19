"""Shared process probes and fixtures for the supervised contract scripts.

The readiness tests run the embedded child fixtures directly and need to read
their fixture source, start them with a controlled environment, observe their
worker processes, and release any worker even when an assertion fails. Keeping
those probe helpers here leaves the test module focused on the contracts it
specifies.
"""

from __future__ import annotations

import ast
import contextlib
import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the fixtures and probes are fixed argv with no shell expansion.
import time
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = Path(__file__).resolve().parents[2]


def _assignment_names(node: ast.Assign) -> list[str | None]:
    """Return the simple names an assignment binds, if any."""
    return [
        target.id if isinstance(target, ast.Name) else None for target in node.targets
    ]


def embedded_child_script(filename: str) -> str:
    """Return the ``_CHILD`` fixture string from *filename*."""
    source = (ROOT / "scripts" / filename).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if "_CHILD" not in _assignment_names(node):
            continue
        value = ast.literal_eval(node.value)
        if not isinstance(value, str):
            msg = "the child fixture must be a string"
            raise TypeError(msg)
        return value
    msg = f"{filename} must define a _CHILD fixture"
    raise AssertionError(msg)


def is_running(pid: int) -> bool:
    """Report whether *pid* names a live, non-zombie process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    state = stat.rsplit(")", 1)[-1].split()[0]
    return state != "Z"


def release_pid_file(path: Path) -> None:
    """Kill the pid recorded in *path*, if it names a live process."""
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, ValueError):
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 5.0
    while is_running(pid):
        if time.monotonic() >= deadline:
            msg = f"process {pid} from {path} survived SIGKILL"
            raise AssertionError(msg)
        time.sleep(0.01)


def wait_for_exit(
    process: subprocess.Popen[str],
    *,
    timeout: float,
) -> None:
    """Require *process* to exit within *timeout*, killing it on expiry."""
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)
        msg = f"fixture did not exit within {timeout}s"
        raise AssertionError(msg) from None


def collect_output(
    process: subprocess.Popen[str],
) -> tuple[int, str, str]:
    """Collect *process* output, failing if a worker still holds the pipes."""
    try:
        stdout, stderr = process.communicate(timeout=5.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5.0)
        msg = "a worker still held the fixture's output pipes"
        raise AssertionError(msg) from None
    if process.returncode is None:
        msg = "an exited fixture owes a status"
        raise AssertionError(msg)
    return process.returncode, stdout, stderr


def start_fixture(
    argv: cabc.Sequence[str],
    env: dict[str, str],
) -> subprocess.Popen[str]:
    """Start a fixture with captured text streams."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
        list(argv),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def child_env(marker: Path, report: Path, **extra: str) -> dict[str, str]:
    """Return an environment for one child fixture case."""
    env = dict(os.environ)
    env.update({
        "WORKER_MARKER": str(marker),
        "GC_COVERAGE_OUTPUT": str(report),
        "WRITE_REPORT": "0",
        **extra,
    })
    return env


def fake_setsid_stub(directory: Path, body: str) -> Path:
    """Write an executable ``setsid`` stub into *directory*."""
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / "setsid"
    stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    stub.chmod(0o755)
    return stub
