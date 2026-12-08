"""Prove the supervision path against real child processes.

The fake-process supervision contracts live in
`test_ci_environment_lock_supervision_contract.py`. This module covers the
portable real-child status and stream propagation and the `_supervise`
delegation.
"""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import typing as typ

from scripts import environment_lock as guard
from scripts import environment_lock_supervise as supervise

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest


def _portable_child(
    argv: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
) -> subprocess.Popen[bytes]:
    """Start a real child without the Windows-only suspended flag."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        list(argv),
        env=dict(environ),
    )


class _AllowingJob:
    """A job that owns the child, reports a clean drain, and releases."""

    def terminate(self) -> bool:
        """Report a completed termination."""
        return True

    def wait_empty(self, _timeout_ms: int = 0) -> bool:
        """Report an empty job."""
        return True

    def close(self) -> None:
        """Release the job uniformly."""


def _attach_allowing_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the supervision path a job on a host without the Windows API."""
    monkeypatch.setattr(
        supervise.WindowsJob,
        "attach",
        lambda _process: _AllowingJob(),
    )


class _AllowingJob:
    """A job that owns the child, reports a clean drain, and releases."""

    def terminate(self) -> bool:
        """Report a completed termination."""
        return True

    def wait_empty(self, _timeout_ms: int = 0) -> bool:
        """Report an empty job."""
        return True

    def close(self) -> None:
        """Release the job uniformly."""


def _attach_allowing_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the supervision path a job on a host without the Windows API."""
    monkeypatch.setattr(
        supervise.WindowsJob,
        "attach",
        lambda _process: _AllowingJob(),
    )


class _FailingJob:
    """A job whose termination fails, selecting the tree fallback."""

    def terminate(self) -> bool:
        """Report a failed termination."""
        return False

    def wait_empty(self, _timeout_ms: int = 0) -> bool:
        """Report an empty job."""
        return True

    def close(self) -> None:
        """Release the job uniformly."""


def _attach_failing_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the supervision path a job that cannot terminate its tree."""
    monkeypatch.setattr(
        supervise.WindowsJob,
        "attach",
        lambda _process: _FailingJob(),
    )


def test_spawn_and_wait_propagates_status_streams_and_marker(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The Windows supervision path returns the child's status and streams."""
    monkeypatch.setattr(supervise, "_start_child", _portable_child)
    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    _attach_allowing_job(monkeypatch)
    code = (
        "import os, sys\n"
        "print('out')\n"
        "print('err', file=sys.stderr)\n"
        "print(os.environ['CUPRUM_ENVIRONMENT_LOCK_HELD'])\n"
        "sys.exit(7)\n"
    )
    status = supervise.spawn_and_wait(
        [sys.executable, "-c", code],
        {guard.MARKER_ENV: "marker-value"},
    )
    captured = capfd.readouterr()
    assert status == 7, "the child's status must propagate"
    assert "out" in captured.out, "standard output must propagate"
    assert "err" in captured.err, "standard error must propagate"
    assert "marker-value" in captured.out, (
        "the child must see the environment lock marker"
    )


def test_supervise_uses_windows_supervision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The nt branch of _supervise delegates to the spawning path."""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(supervise, "_start_child", _portable_child)
    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    _attach_allowing_job(monkeypatch)
    status = guard._supervise(
        [sys.executable, "-c", "import sys; sys.exit(9)"],
        {},
    )
    assert status == 9, "the Windows branch must return the child's status"
