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
def test_reentry_requires_ownership_evidence(tmp_path: pth.Path) -> None:
    """A live owner's marker or held descriptor proves re-entry, a dead one not."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    identity = os.path.normcase(str(request.lock_path))
    fd = backend.open_lock_file(request.lock_path)
    unrelated = os.open(os.devnull, os.O_RDONLY)
    dead = _reaped_pid()
    try:
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        backend.write_holder(fd, ["uv"])
        live = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{fd}"}
        unrelated_live = {
            guard.MARKER_ENV: f"{identity}:{os.getpid()}:{unrelated}",
        }
        unrelated_dead = {
            guard.MARKER_ENV: f"{identity}:{dead}:{unrelated}",
        }
        malformed = {guard.MARKER_ENV: f"{identity}:{os.getpid()}"}
        assert marker_guard._marker_matches(live, request), (
            "the inherited descriptor must permit re-entry"
        )
        assert marker_guard._marker_matches(unrelated_live, request), (
            "the live recorded owner must permit re-entry without a descriptor"
        )
        assert not marker_guard._marker_matches(unrelated_dead, request), (
            "a dead owner must not re-enter through an unrelated descriptor"
        )
        assert not marker_guard._marker_matches(malformed, request), (
            "a marker without a descriptor must not re-enter"
        )
    finally:
        os.close(unrelated)
    os.close(fd)
    assert not guard._marker_matches(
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
def test_a_reused_descriptor_is_adopted_with_fresh_metadata(
    tmp_path: pth.Path,
) -> None:
    """A marker descriptor for a free lock is adopted and republished."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    identity = os.path.normcase(str(request.lock_path))
    fd = backend.open_lock_file(request.lock_path)
    environ = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{fd}"}
    try:
        assert not os.get_inheritable(fd), "the fresh descriptor starts private"
        assert marker_guard._marker_matches(environ, request), (
            "a fresh descriptor for a free lock proves re-entry"
        )
        assert marker_guard._adopt_descriptor(environ, request, ["uv"]), (
            "the descriptor holding the lock must be adopted"
        )
        assert os.get_inheritable(fd), (
            "the adopted descriptor must survive the command's exec"
        )
        assert not backend.try_hold_lock(request.lock_path), (
            "the adopted descriptor must keep the lock held"
        )
        assert backend.holder_pid(backend.read_holder(request.lock_path)) == (
            os.getpid()
        ), "the adopted owner must republish the holder record"
        assert environ[guard.MARKER_ENV] == (f"{identity}:{os.getpid()}:{fd}"), (
            "the adopted owner must republish the inherited marker"
        )
    finally:
        os.close(fd)


def test_an_unrelated_descriptor_is_not_adopted(tmp_path: pth.Path) -> None:
    """A reused number that does not hold the lock must not be inherited."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    identity = os.path.normcase(str(request.lock_path))
    real = backend.open_lock_file(request.lock_path)
    read_fd, write_fd = os.pipe()
    try:
        backend.acquire_lock(real, lock_path=request.lock_path, timeout=0)
        backend.write_holder(real, ["uv"])
        environ = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{write_fd}"}
        assert marker_guard._marker_matches(environ, request), (
            "the live recorded holder must permit the fallback"
        )
        assert not marker_guard._adopt_descriptor(environ, request, ["uv"]), (
            "an unrelated descriptor must not be adopted"
        )
        assert not os.get_inheritable(write_fd), (
            "the unrelated descriptor must stay private"
        )
    finally:
        os.close(read_fd)
        os.close(write_fd)
        os.close(real)


class _ReplacedError(Exception):
    """A captured process replacement that ends the guarded run."""


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows children do not inherit the byte-range lock",
)
def test_the_guarded_run_republishes_an_adopted_owner(tmp_path: pth.Path) -> None:
    """A stale marker that adopts a free lock republishes the owner metadata."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    identity = os.path.normcase(str(request.lock_path))
    fd = backend.open_lock_file(request.lock_path)
    captured: dict[str, str] = {}

    def replace(_argv: list[str], environ: dict[str, str]) -> typ.NoReturn:
        """Capture the child environment and stop before a real exec."""
        captured.update(environ)
        raise _ReplacedError

    try:
        with pytest.raises(_ReplacedError):
            guard.run(
                ["--worktree", str(root), "--", "true"],
                environ={
                    guard.MARKER_ENV: f"{identity}:{os.getpid()}:{fd}",
                },
                hooks=guard.ExecutionHooks(replace=replace),
            )
        assert captured[guard.MARKER_ENV] == (f"{identity}:{os.getpid()}:{fd}"), (
            "the guarded run must republish the marker for the adopted owner"
        )
        assert backend.holder_pid(backend.read_holder(request.lock_path)) == (
            os.getpid()
        ), "the guarded run must republish the holder record"
    finally:
        os.close(fd)


def test_the_recorded_ancestry_keeps_a_live_owner_reentrant(
    tmp_path: pth.Path,
) -> None:
    """An adopting child must not lock an earlier live owner out."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    parent = os.getppid()
    try:
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        backend.write_holder(fd, ["uv"], previous_pids=(parent,))
        hooks = ExecutionHooks(probe=lambda _path: False)
        assert marker_guard._recorded_holder_matches(parent, request, hooks), (
            "a live ancestor in the recorded ancestry must still re-enter"
        )
        assert marker_guard._recorded_holder_matches(os.getpid(), request, hooks), (
            "the newest owner must re-enter"
        )
        dead = _reaped_pid()
        assert not marker_guard._recorded_holder_matches(dead, request, hooks), (
            "a pid outside the recorded ancestry must not re-enter"
        )
    finally:
        os.close(fd)


@pytest.mark.parametrize("recorded", ["dead", "reused"])
def test_a_stale_record_admits_the_live_marker_owner(
    tmp_path: pth.Path,
    recorded: str,
) -> None:
    """A stale or reused recording must not lock the live owner out."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    older = _reaped_pid() if recorded == "dead" else os.getppid()
    try:
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        os.ftruncate(fd, 1)
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, f"{older} uv\n".encode())
        assert marker_guard._recorded_holder_matches(
            os.getpid(), request, ExecutionHooks()
        ), "a live marker owner must re-enter past a stale record"
    finally:
        os.close(fd)


def test_a_failed_confirmation_read_admits_the_live_marker_owner(
    tmp_path: pth.Path,
) -> None:
    """A record that becomes unreadable after the probe must not deadlock."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    try:
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        backend.write_holder(fd, ["uv"])

        def probe(_path: pth.Path) -> bool:
            """Truncate the record after the first read, then fail the probe."""
            os.ftruncate(fd, 1)
            return False

        hooks = ExecutionHooks(probe=probe)
        assert marker_guard._recorded_holder_matches(os.getpid(), request, hooks), (
            "a failed confirmation read must fall back to the live marker"
        )
    finally:
        os.close(fd)
