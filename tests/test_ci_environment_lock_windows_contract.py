"""Prove the Windows supervision and byte-range lock paths.

The POSIX lifetime contract lives in
`tests/test_ci_environment_lock_behaviour.py`, and the platform-neutral policy
in `tests/test_ci_environment_lock_policy_contract.py`. This module exercises
the `os.name == "nt"` branch on any host and the real `msvcrt` lock on Windows.
"""

from __future__ import annotations

import errno
import os
import sys
import time
import typing as typ

import pytest

from scripts import environment_lock as guard
from scripts import environment_lock_backend as guard_backend
from tests.helpers.environment_lock_fixture import make_guard_worktree
from tests.helpers.environment_lock_support import (
    GuardOptions,
    run_guard,
    spawn_guard,
    terminate_process,
    wait_process,
)

if typ.TYPE_CHECKING:
    import pathlib as pth
    import subprocess


def test_spawn_and_wait_propagates_status_streams_and_marker(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The Windows supervision path returns the child's status and streams."""
    code = (
        "import os, sys\n"
        "print('out')\n"
        "print('err', file=sys.stderr)\n"
        "print(os.environ['CUPRUM_ENVIRONMENT_LOCK_HELD'])\n"
        "sys.exit(7)\n"
    )
    status = guard._spawn_and_wait(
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
    status = guard._supervise(
        [sys.executable, "-c", "import sys; sys.exit(9)"],
        {},
    )
    assert status == 9, "the Windows branch must return the child's status"


class _Completed:
    """A completed process result with a chosen status."""

    def __init__(self, returncode: int) -> None:
        """Store the result status."""
        self.returncode = returncode


class _InterruptedProcess:
    """A child whose first wait is interrupted."""

    pid = 4321

    def __init__(self) -> None:
        """Record that the child has not been terminated yet."""
        self.terminated = False
        self.calls = 0

    def __enter__(self) -> _InterruptedProcess:
        """Return the child as its own context."""
        return self

    def __exit__(self, *_exc: object) -> bool:
        """Leave the exception to the caller."""
        return False

    def wait(self) -> int:
        """Interrupt the first wait, then report termination."""
        self.calls += 1
        if self.calls == 1:
            raise KeyboardInterrupt
        return -15

    def terminate(self) -> None:
        """Record the termination request."""
        self.terminated = True


def test_spawn_and_wait_terminates_the_tree_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted wait ends the command tree, not only its direct child."""
    calls: list[list[str]] = []
    process = _InterruptedProcess()

    def fake_run(argv: list[str], **_kwargs: object) -> _Completed:
        """Record the tree-termination command instead of running it."""
        calls.append(argv)
        return _Completed(0)

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    monkeypatch.setattr(
        guard.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert guard._spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert calls == [["taskkill", "/PID", "4321", "/T", "/F"]], (
        f"the whole tree must be terminated, got: {calls}"
    )
    assert not process.terminated, (
        "the tree kill must replace the direct-child termination"
    )


def test_spawn_and_wait_falls_back_without_a_tree_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host without taskkill still terminates the direct child."""
    process = _InterruptedProcess()

    def fake_run(_argv: list[str], **_kwargs: object) -> _Completed:
        """Report that the tree-termination tool is unavailable."""
        message = "taskkill is unavailable"
        raise OSError(message)

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    monkeypatch.setattr(
        guard.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert guard._spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert process.terminated, "the direct child must be terminated as a fallback"


def test_spawn_and_wait_reports_an_unconfirmed_tree_kill(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed tree kill is reported rather than treated as completed."""
    process = _InterruptedProcess()

    def fake_run(_argv: list[str], **_kwargs: object) -> _Completed:
        """Report that taskkill could not stop the tree."""
        return _Completed(1)

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    monkeypatch.setattr(
        guard.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert guard._spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert process.terminated, "the direct child must still be terminated"
    assert "could not be confirmed stopped" in capsys.readouterr().err, (
        "an unconfirmed tree kill must be reported"
    )


def test_spawn_and_wait_uses_the_job_before_the_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Windows path terminates the job instead of the direct-child fallback."""
    events: list[str] = []
    process = _InterruptedProcess()

    class FakeJob:
        """A job that records termination and release."""

        def terminate(self) -> bool:
            """Record the job termination."""
            events.append("terminate")
            return True

        def close(self) -> None:
            """Record the job release."""
            events.append("close")

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        guard.WindowsJob,
        "attach",
        lambda _process: FakeJob(),
    )
    monkeypatch.setattr(guard.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        guard,
        "_terminate_tree",
        lambda _process: events.append("fallback"),
    )
    assert guard._spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert events == ["terminate", "close"], (
        f"the job, not the fallback, must clean up: {events}"
    )


def _wait_until_ready(
    process: subprocess.Popen[bytes],
    ready: pth.Path,
) -> None:
    """Wait for the holder child to signal that the lock is held."""
    deadline = time.monotonic() + 60.0
    while not ready.exists():
        status = process.poll()
        if status is not None:
            _status, _stdout, stderr = wait_process(process)
            message = (
                f"the lock holder exited with {status} before signalling "
                f"readiness: {stderr}"
            )
            raise AssertionError(message)
        if time.monotonic() >= deadline:
            message = "the lock holder did not signal readiness within 60s"
            raise AssertionError(message)
        time.sleep(0.02)


@pytest.mark.skipif(os.name != "nt", reason="the real Windows lock path")
def test_the_windows_lock_path_reports_contention_then_reacquires(
    tmp_path: pth.Path,
) -> None:
    """A held byte-range lock refuses a contender and frees on release."""
    root = make_guard_worktree(tmp_path)
    ready = tmp_path / "holder-ready"
    release = tmp_path / "holder-release"
    holder_code = (
        "import pathlib, sys, time\n"
        "ready, release = map(pathlib.Path, sys.argv[1:3])\n"
        "ready.write_text('ready', encoding='utf-8')\n"
        "deadline = time.monotonic() + 60\n"
        "while not release.exists():\n"
        "    if time.monotonic() > deadline:\n"
        "        raise SystemExit(9)\n"
        "    time.sleep(0.02)\n"
    )
    holder = spawn_guard(
        root,
        [sys.executable, "-c", holder_code, str(ready), str(release)],
        options=GuardOptions(timeout=30),
    )
    try:
        _wait_until_ready(holder, ready)
        contender = run_guard(
            root,
            [sys.executable, "-c", "pass"],
            options=GuardOptions(nonblocking=True),
        )
        assert contender.returncode == 75, (
            "a held lock must refuse the contender with status 75, got "
            f"{contender.returncode}: {contender.stderr}"
        )
        release.write_text("release", encoding="utf-8")
        status, _stdout, stderr = wait_process(holder)
        assert status == 0, f"the holder must exit 0 after release: {stderr}"
    finally:
        release.write_text("release", encoding="utf-8")
        terminate_process(holder)
    reacquired = run_guard(
        root,
        [sys.executable, "-c", "pass"],
        options=GuardOptions(timeout=10),
    )
    assert reacquired.returncode == 0, (
        f"the released lock must be reacquired: {reacquired.stderr}"
    )


def test_try_lock_windows_uses_non_blocking_locking() -> None:
    """The Windows attempt translates a held byte-range lock into a refusal."""
    calls: list[tuple[int, int, int]] = []

    class FakeMsvcrt:
        """A stand-in for msvcrt exposing the two names the guard uses."""

        LK_NBLCK = 7

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Record the attempt and report success."""
            calls.append((fd, mode, count))

    assert guard_backend._try_lock_windows(3, module=FakeMsvcrt), (
        "a successful byte-range lock must report acquisition"
    )
    assert calls == [(3, 7, 1)], f"the attempt used unexpected arguments: {calls}"

    class HeldMsvcrt(FakeMsvcrt):
        """A stand-in whose lock attempt reports contention."""

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Raise the error Windows uses for a held lock."""
            raise OSError(errno.EACCES, "locked")

    assert not guard_backend._try_lock_windows(3, module=HeldMsvcrt), (
        "a held byte-range lock must report contention"
    )

    class BrokenMsvcrt(FakeMsvcrt):
        """A stand-in whose lock attempt reports a real I/O failure."""

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Raise an error that is not lock contention."""
            raise OSError(errno.EIO, "broken")

    with pytest.raises(OSError, match="broken"):
        guard_backend._try_lock_windows(3, module=BrokenMsvcrt)
