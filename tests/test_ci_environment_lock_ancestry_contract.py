"""Prove the holder record's adoption ancestry survives concurrency.

The record is diagnostic metadata, but re-entry for a descendant that closed
the lock descriptor depends on it. These contracts drive real concurrent
adopters and a long run of exited adopters through the backend.
"""

from __future__ import annotations

import contextlib
import os
import pathlib as pth
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys

from scripts import environment_lock as guard
from scripts import environment_lock_backend as backend
from tests.helpers.environment_lock_fixture import make_guard_worktree

_ADOPTER_SCRIPT = """
import os
import pathlib as pth
import sys
import time

sys.path.insert(0, sys.argv[3])
from scripts import environment_lock_backend as backend

path, barrier = pth.Path(sys.argv[1]), pth.Path(sys.argv[2])
deadline = time.monotonic() + 10
while not barrier.exists():
    if time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(0.01)
fd = backend.open_lock_file(path)
backend.append_holder(fd, ["uv"])
os.close(fd)
"""


def _reaped_pids(count: int) -> list[int]:
    """Return identifiers of reaped children, one per spawned process."""
    with contextlib.ExitStack() as stack:
        processes = [
            stack.enter_context(subprocess.Popen([sys.executable, "-c", "pass"]))
            for _ in range(count)
        ]
        return [process.pid for process in processes]


def test_concurrent_adopters_keep_each_other_reentrant(
    tmp_path: pth.Path,
) -> None:
    """Concurrent adopters must not erase a sibling from the ancestry."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    parent = os.getppid()
    barrier = tmp_path / "adopt-barrier"
    fd = backend.open_lock_file(request.lock_path)
    try:
        backend.write_holder(fd, ["uv"], previous_pids=(parent,))
    finally:
        os.close(fd)
    repo = pth.Path(__file__).resolve().parents[1]
    command = [
        sys.executable,
        "-c",
        _ADOPTER_SCRIPT,
        str(request.lock_path),
        str(barrier),
        str(repo),
    ]
    with contextlib.ExitStack() as stack:
        first = stack.enter_context(
            subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
                command,
            ),
        )
        second = stack.enter_context(
            subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
                command,
            ),
        )
        barrier.write_text("go", encoding="utf-8")
        assert first.wait(timeout=10) == 0, "the first adopter must finish"
        assert second.wait(timeout=10) == 0, "the second adopter must finish"
    lineage = backend.holder_pids(backend.read_holder(request.lock_path))
    assert parent in lineage, "the live parent must survive concurrent adopters"
    assert first.pid in lineage, "the first adopter must remain recorded"
    assert second.pid in lineage, "the second adopter must remain recorded"


def test_dead_adopters_are_pruned_before_the_live_owner(tmp_path: pth.Path) -> None:
    """A long run of exited adopters must not evict a live owner."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    parent = os.getppid()
    dead = _reaped_pids(40)
    record = "+".join(str(pid) for pid in [*dead, parent])
    fd = backend.open_lock_file(request.lock_path)
    try:
        os.ftruncate(fd, 1)
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, f"{record} uv\n".encode())
        backend.append_holder(fd, ["uv"])
        lineage = backend.holder_pids(backend.read_holder(request.lock_path))
    finally:
        os.close(fd)
    assert os.getpid() in lineage, "the adopter must be recorded first"
    assert parent in lineage, "the live owner must survive dead adopters"
    assert not any(pid in lineage for pid in dead), (
        f"exited adopters must be pruned: {lineage}"
    )
