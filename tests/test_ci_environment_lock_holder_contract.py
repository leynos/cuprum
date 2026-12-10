"""Prove the lock file's holder record and the re-entry marker.

The other policy contracts live in `test_ci_environment_lock_policy_contract.py`.
"""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import typing as typ

from scripts import environment_lock as guard
from scripts import environment_lock_backend as backend
from scripts.environment_lock_execution import ExecutionHooks, pid_is_alive
from tests.helpers.environment_lock_fixture import make_guard_worktree

if typ.TYPE_CHECKING:
    import pathlib as pth


def test_the_lock_file_records_the_holder(tmp_path: pth.Path) -> None:
    """The lock file names the holder for contention diagnostics."""
    root = make_guard_worktree(tmp_path)
    lock = guard.lock_path_for(root, None)
    fd = backend.open_lock_file(lock)
    try:
        backend.write_holder(fd, ["uv", "run", "pytest"])
        status = backend.read_holder(lock)
        assert status.state is backend.HolderState.RECORDED, (
            "the lock must report a recorded holder"
        )
        assert backend.describe_holder(status) == (f"held by pid {os.getpid()} (uv)"), (
            "the holder record must carry the pid and program name only"
        )
    finally:
        os.close(fd)


def test_a_missing_holder_record_is_explicitly_absent(tmp_path: pth.Path) -> None:
    """A lock without a holder record reports ``None``, not a fake holder."""
    status = backend.read_holder(tmp_path / "missing.lock")
    assert status.state is backend.HolderState.ABSENT, (
        "a missing lock file must report an explicit absence"
    )
    assert backend.holder_pid(status) is None, (
        "a missing lock file must not report a holder pid"
    )


def test_an_unreadable_holder_record_is_explicitly_absent(tmp_path: pth.Path) -> None:
    """A read failure is reported as absence, not disguised as a holder."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("occupied", encoding="utf-8")
    unreadable = blocker / "environment.lock"
    status = backend.read_holder(unreadable)
    assert status.state is backend.HolderState.UNREADABLE, (
        "an unreadable lock path must report an explicit read failure"
    )
    assert backend.holder_pid(status) is None, (
        "an unreadable lock path must not report a holder pid"
    )


def test_a_marker_from_an_exited_owner_does_not_reenter(tmp_path: pth.Path) -> None:
    """A descendant that outlived its owner must acquire the lock again."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    identity = os.path.normcase(str(request.lock_path))
    live = {guard.MARKER_ENV: f"{identity}:{os.getpid()}"}
    try:
        backend.write_holder(fd, ["uv"])
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        stale = {guard.MARKER_ENV: f"{identity}:{os.getpid() + 1}"}
        assert guard._marker_matches(live, request), (
            "the live holder's marker must remain reentrant"
        )
        assert not guard._marker_matches(stale, request), (
            "a marker naming another holder must not re-enter"
        )
        assert not guard._marker_matches({guard.MARKER_ENV: identity}, request), (
            "a marker without a holder pid must not re-enter"
        )
    finally:
        os.close(fd)
    assert not guard._marker_matches(live, request), (
        "a marker from an owner that no longer holds the lock must not re-enter"
    )


def _reaped_pid() -> int:
    """Return the identifier of a child that has exited and been reaped."""
    with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
        process.wait()
        return process.pid


def test_liveness_distinguishes_a_reaped_child() -> None:
    """Only a process that no longer exists is reported dead."""
    assert pid_is_alive(os.getpid()), "the current process must be alive"
    assert not pid_is_alive(_reaped_pid()), "a reaped child must not be reported alive"


def test_a_stale_marker_cannot_reenter_while_a_new_holder_owns_the_lock(
    tmp_path: pth.Path,
) -> None:
    """A record naming a dead owner must refuse re-entry under a new holder."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    dead = _reaped_pid()
    identity = os.path.normcase(str(request.lock_path))
    marker = {guard.MARKER_ENV: f"{identity}:{dead}"}
    fd = backend.open_lock_file(request.lock_path)
    try:
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        # Byte zero carries the Windows lock; metadata starts after it.
        os.ftruncate(fd, 1)
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, f"{dead} uv\n".encode())
        recorded = backend.holder_pid(backend.read_holder(request.lock_path))
        assert recorded == dead, "the record must name the dead owner"
        assert not backend.try_hold_lock(request.lock_path), (
            "the test must hold the lock while the stale marker is checked"
        )
        assert not guard._marker_matches(marker, request), (
            "a marker whose recorded owner has exited must not re-enter"
        )
    finally:
        os.close(fd)


def _write_holder_record(lock: pth.Path, pid: int) -> None:
    """Write a holder record naming *pid* without taking the lock."""
    with lock.open("r+b") as stream:
        stream.truncate(1)
        stream.seek(1)
        stream.write(f"{pid} uv\n".encode())


def _interleaving_hooks(lock: pth.Path, second: int) -> ExecutionHooks:
    """Return hooks that switch the recorded holder during the probe."""

    def probe(_path: pth.Path) -> bool:
        """Rewrite the record as the new owner would, then fail the probe."""
        _write_holder_record(lock, second)
        return False

    return ExecutionHooks(
        is_alive=lambda _pid: True,
        probe=probe,
    )


def test_a_holder_switch_between_the_read_and_probe_refuses_reentry(
    tmp_path: pth.Path,
) -> None:
    """A record rewritten by the new owner must refuse the stale marker."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    os.close(fd)
    first, second = 111111, 222222
    _write_holder_record(request.lock_path, first)
    identity = os.path.normcase(str(request.lock_path))
    marker = {guard.MARKER_ENV: f"{identity}:{first}"}
    hooks = _interleaving_hooks(request.lock_path, second)
    assert not guard._marker_matches(marker, request, hooks), (
        "a marker whose owner was replaced during the probe must not re-enter"
    )


def test_an_owner_that_exits_before_confirmation_refuses_reentry(
    tmp_path: pth.Path,
) -> None:
    """A record that still names an exited owner must refuse the marker."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    os.close(fd)
    owner = 333333
    _write_holder_record(request.lock_path, owner)
    identity = os.path.normcase(str(request.lock_path))
    marker = {guard.MARKER_ENV: f"{identity}:{owner}"}
    readings = iter([True, False])
    hooks = ExecutionHooks(
        is_alive=lambda _pid: next(readings),
        probe=lambda _path: False,
    )
    assert not guard._marker_matches(marker, request, hooks), (
        "an owner that exited before confirmation must not re-enter"
    )
