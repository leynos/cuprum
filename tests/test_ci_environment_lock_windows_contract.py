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
import typing as typ

import pytest

from scripts import environment_lock as guard
from scripts import environment_lock_backend as guard_backend
from tests.helpers.environment_lock_fixture import make_guard_worktree
from tests.helpers.environment_lock_support import GuardOptions, run_guard

if typ.TYPE_CHECKING:
    import pathlib as pth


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


def test_spawn_and_wait_returns_130_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted wait terminates the child and reports 130."""

    class FakeProcess:
        """A child whose first wait is interrupted."""

        def __init__(self) -> None:
            """Record that the child has not been terminated yet."""
            self.terminated = False
            self.calls = 0

        def __enter__(self) -> FakeProcess:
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

    process = FakeProcess()
    monkeypatch.setattr(
        guard.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert guard._spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert process.terminated, "the child must be terminated"


@pytest.mark.skipif(os.name != "nt", reason="the real Windows lock path")
def test_the_windows_lock_path_acquires_and_releases(
    tmp_path: pth.Path,
) -> None:
    """The real byte-range lock is acquired, released, and reacquired."""
    root = make_guard_worktree(tmp_path)
    command = [sys.executable, "-c", "pass"]
    first = run_guard(root, command, options=GuardOptions(timeout=10))
    assert first.returncode == 0, f"the first acquisition failed: {first.stderr}"
    second = run_guard(root, command, options=GuardOptions(nonblocking=True))
    assert second.returncode == 0, (
        f"the lock was not released for a second acquisition: {second.stderr}"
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
