"""Prove the Windows byte-range lock path on a real Windows host.

The supervision and process-tree contracts live in
`tests/test_ci_environment_lock_supervision_contract.py`; the POSIX lifetime
contract lives in `tests/test_ci_environment_lock_behaviour.py`. This module
keeps the real `msvcrt` lock test, which runs only on Windows.
"""

from __future__ import annotations

import errno
import os
import sys
import time
import typing as typ

import pytest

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
def _assert_contender_names_the_recorded_holder(
    contender: subprocess.CompletedProcess[str],
    root: pth.Path,
) -> None:
    """Require a refused contender to name the recorded holder."""
    assert contender.returncode == 75, (
        "a held lock must refuse the contender with status 75, got "
        f"{contender.returncode}: {contender.stderr}"
    )
    lock_path = root / ".cache" / "cuprum-environment.lock"
    recorded = guard_backend.holder_pid(guard_backend.read_holder(lock_path))
    assert recorded is not None, "the holder must have recorded its pid"
    assert f"held by pid {recorded}" in contender.stderr, (
        "the Windows contender must read the holder record beside the locked "
        f"byte: {contender.stderr}"
    )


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
        _assert_contender_names_the_recorded_holder(contender, root)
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


def test_try_lock_windows_uses_non_blocking_locking(tmp_path: pth.Path) -> None:
    """The Windows attempt translates a held byte-range lock into a refusal."""
    calls: list[tuple[int, int, int]] = []
    lock_file = tmp_path / "environment.lock"
    lock_file.write_bytes(b"\0")

    class FakeMsvcrt:
        """A stand-in for msvcrt exposing the two names the guard uses."""

        LK_NBLCK = 7

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Record the attempt and report success."""
            calls.append((fd, mode, count))

    with lock_file.open("r+b") as handle:
        descriptor = handle.fileno()
        assert guard_backend._try_lock_windows(descriptor, module=FakeMsvcrt), (
            "a successful byte-range lock must report acquisition"
        )
    assert calls == [(descriptor, 7, 1)], (
        f"the attempt used unexpected arguments: {calls}"
    )

    class HeldMsvcrt(FakeMsvcrt):
        """A stand-in whose lock attempt reports contention."""

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Raise the error Windows uses for a held lock."""
            raise OSError(errno.EACCES, "locked")

    with lock_file.open("r+b") as handle:
        assert not guard_backend._try_lock_windows(
            handle.fileno(),
            module=HeldMsvcrt,
        ), "a held byte-range lock must report contention"

    class BrokenMsvcrt(FakeMsvcrt):
        """A stand-in whose lock attempt reports a real I/O failure."""

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Raise an error that is not lock contention."""
            raise OSError(errno.EIO, "broken")

    with lock_file.open("r+b") as handle, pytest.raises(OSError, match="broken"):
        guard_backend._try_lock_windows(handle.fileno(), module=BrokenMsvcrt)
