"""Prove the lock file's holder record and the re-entry marker.

The other policy contracts live in `test_ci_environment_lock_policy_contract.py`.
"""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import typing as typ

import pytest

from scripts import environment_lock as guard
from scripts import environment_lock_backend as backend
from scripts import environment_lock_marker as marker_guard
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


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows children do not inherit the byte-range lock",
)
def test_reentry_requires_the_inherited_descriptor(tmp_path: pth.Path) -> None:
    """Only a descriptor that still holds the lock proves re-entry ownership."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    identity = os.path.normcase(str(request.lock_path))
    fd = backend.open_lock_file(request.lock_path)
    unrelated = os.open(os.devnull, os.O_RDONLY)
    try:
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        live = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{fd}"}
        other = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{unrelated}"}
        malformed = {guard.MARKER_ENV: f"{identity}:{os.getpid()}"}
        assert marker_guard._marker_matches(live, request), (
            "the inherited descriptor must permit re-entry"
        )
        assert not marker_guard._marker_matches(other, request), (
            "a descriptor naming another file must not re-enter"
        )
        assert not marker_guard._marker_matches(malformed, request), (
            "a marker without a descriptor must not re-enter"
        )
    finally:
        os.close(unrelated)
    os.close(fd)
    assert not marker_guard._marker_matches(
        {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{fd}"},
        request,
    ), "a closed descriptor from an exited owner must not re-enter"


def _reaped_pid() -> int:
    """Return the identifier of a child that has exited and been reaped."""
    with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
        process.wait()
        return process.pid


def test_liveness_distinguishes_a_reaped_child() -> None:
    """Only a process that no longer exists is reported dead."""
    assert pid_is_alive(os.getpid()), "the current process must be alive"
    assert not pid_is_alive(_reaped_pid()), "a reaped child must not be reported alive"


def test_a_holder_switch_between_the_read_and_probe_refuses_recorded_reentry(
    tmp_path: pth.Path,
) -> None:
    """The Windows record check must refuse a record rewritten by a new owner."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    os.close(fd)
    first, second = 111111, 222222
    _write_holder_record(request.lock_path, first)
    hooks = _interleaving_hooks(request.lock_path, second)
    assert not marker_guard._recorded_holder_matches(first, request, hooks), (
        "a recorded holder replaced during the probe must not re-enter"
    )


def test_an_owner_that_exits_before_confirmation_refuses_recorded_reentry(
    tmp_path: pth.Path,
) -> None:
    """The Windows record check must refuse a recorded holder that exited."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    os.close(fd)
    owner = 333333
    _write_holder_record(request.lock_path, owner)
    readings = iter([True, False])
    hooks = ExecutionHooks(
        is_alive=lambda _pid: next(readings),
        probe=lambda _path: False,
    )
    assert not marker_guard._recorded_holder_matches(owner, request, hooks), (
        "an owner that exited before confirmation must not re-enter"
    )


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


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows children do not inherit the byte-range lock",
)
def test_a_reused_descriptor_is_retained_for_the_command(
    tmp_path: pth.Path,
) -> None:
    """A marker descriptor for a free lock is acquired and made inheritable."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    identity = os.path.normcase(str(request.lock_path))
    fd = backend.open_lock_file(request.lock_path)
    marker = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{fd}"}
    try:
        assert not os.get_inheritable(fd), "the fresh descriptor starts private"
        assert marker_guard._marker_matches(marker, request), (
            "a fresh descriptor for a free lock proves re-entry"
        )
        marker_guard._retain_descriptor(marker, request)
        assert os.get_inheritable(fd), (
            "the adopted descriptor must survive the command's exec"
        )
        assert not backend.try_hold_lock(request.lock_path), (
            "the adopted descriptor must keep the lock held"
        )
    finally:
        os.close(fd)
