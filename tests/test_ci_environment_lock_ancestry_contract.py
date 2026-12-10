"""Prove the holder record's ancestry survives concurrency and contention.

The record is diagnostic metadata, but re-entry for a descendant that closed
the lock descriptor depends on it. These contracts drive real concurrent
adopters, live owners beyond the previous cap, and a stopped metadata writer.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import os
import pathlib as pth
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import time
import typing as typ

import pytest

from scripts import environment_lock as guard
from scripts import environment_lock_backend as backend
from tests.helpers.environment_lock_fixture import make_guard_worktree

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="these contracts exercise POSIX metadata locks",
)

_ADOPTER_SCRIPT = """
import os
import pathlib as pth
import sys
import time

sys.path.insert(0, sys.argv[5])
from scripts import environment_lock_backend as backend

path, start, done, release = (pth.Path(arg) for arg in sys.argv[1:5])
deadline = time.monotonic() + 10
while not start.exists():
    if time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(0.01)
fd = backend.open_lock_file(path)
backend.append_holder(fd, ["uv"])
done.write_text(str(os.getpid()), encoding="utf-8")
deadline = time.monotonic() + 10
while not release.exists():
    if time.monotonic() > deadline:
        raise SystemExit(4)
    time.sleep(0.01)
os.close(fd)
"""

_METADATA_HOLDER_SCRIPT = """
import fcntl
import os
import pathlib as pth
import sys
import time

path, ready = pth.Path(sys.argv[1]), pth.Path(sys.argv[2])
fd = os.open(path, os.O_RDWR)
fcntl.lockf(fd, fcntl.LOCK_EX, 4096, 1)
ready.write_text("locked", encoding="utf-8")
time.sleep(5)
"""


class _ReenteredError(Exception):
    """A captured process replacement that proves re-entry."""


def _request(root: pth.Path) -> guard.LockRequest:
    """Return the lock request for a disposable worktree."""
    return guard.LockRequest(worktree=root, lock_path=guard.lock_path_for(root, None))


def _spawn(script: str, *args: object) -> subprocess.Popen[bytes]:
    """Start a fixture child with a fixed argv."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [sys.executable, "-c", script, *(str(arg) for arg in args)],
    )


def _wait_for(path: pth.Path, *, timeout: float = 10.0) -> None:
    """Wait for a fixture child to announce a state through a file."""
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {path.name}")
        time.sleep(0.01)


@dc.dataclass(slots=True)
class _Adopters:
    """The start, done, and release files for the adopter children."""

    starts: list[pth.Path]
    dones: list[pth.Path]
    releases: list[pth.Path]


def _spawn_adopters(
    tmp_path: pth.Path,
    request: guard.LockRequest,
    stack: contextlib.ExitStack,
) -> _Adopters:
    """Start two adopters that wait for their start and release files."""
    repo = pth.Path(__file__).resolve().parents[1]
    adopters = _Adopters([], [], [])
    for index in range(2):
        start = tmp_path / f"start-{index}"
        done = tmp_path / f"done-{index}"
        release = tmp_path / f"release-{index}"
        stack.enter_context(
            _spawn(_ADOPTER_SCRIPT, request.lock_path, start, done, release, repo),
        )
        adopters.starts.append(start)
        adopters.dones.append(done)
        adopters.releases.append(release)
    return adopters


def test_concurrent_adopters_keep_each_other_reentrant(
    tmp_path: pth.Path,
) -> None:
    """Concurrent adopters must not erase each other or the live owner."""
    root = make_guard_worktree(tmp_path)
    request = _request(root)
    with contextlib.ExitStack() as stack:
        fd = backend.open_lock_file(request.lock_path)
        stack.callback(os.close, fd)
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        backend.write_holder(fd, ["uv"], previous_pids=(os.getppid(),))
        adopters = _spawn_adopters(tmp_path, request, stack)
        for start in adopters.starts:
            start.write_text("go", encoding="utf-8")
        for done in adopters.dones:
            _wait_for(done)
        lineage = backend.holder_pids(backend.read_holder(request.lock_path))
        assert os.getpid() in lineage, "the live owner must remain recorded"
        for done in adopters.dones:
            pid = int(done.read_text(encoding="utf-8"))
            assert pid in lineage, f"adopter {pid} must remain recorded: {lineage}"
        identity = os.path.normcase(str(request.lock_path))
        marker = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:0"}

        def replace(
            _argv: list[str],
            _environ: dict[str, str],
        ) -> typ.NoReturn:
            """Capture the re-entered command instead of replacing the process."""
            raise _ReenteredError

        with pytest.raises(_ReenteredError):
            guard.run(
                ["--worktree", str(root), "--", "true"],
                environ=marker,
                hooks=guard.ExecutionHooks(replace=replace),
            )
        for release in adopters.releases:
            release.write_text("go", encoding="utf-8")


def test_live_owners_beyond_the_previous_cap_survive(tmp_path: pth.Path) -> None:
    """More than 32 live adopters must not evict a live owner."""
    root = make_guard_worktree(tmp_path)
    request = _request(root)
    stop = "import time; time.sleep(30)"
    with contextlib.ExitStack() as stack:
        live = [
            stack.enter_context(
                subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
                    [sys.executable, "-c", stop],
                ),
            )
            for _ in range(34)
        ]
        fd = backend.open_lock_file(request.lock_path)
        try:
            previous = (os.getppid(), *(process.pid for process in live))
            backend.write_holder(fd, ["uv"], previous_pids=previous)
            backend.append_holder(fd, ["uv"])
            lineage = backend.holder_pids(backend.read_holder(request.lock_path))
        finally:
            os.close(fd)
        for process in live:
            process.terminate()
    assert os.getppid() in lineage, "the original live owner must survive"
    for process in live:
        assert process.pid in lineage, f"live adopter {process.pid} must survive"


def test_metadata_contention_is_bounded(tmp_path: pth.Path) -> None:
    """A stopped metadata writer must not block or corrupt the record."""
    root = make_guard_worktree(tmp_path)
    request = _request(root)
    ready = tmp_path / "metadata-ready"
    with contextlib.ExitStack() as stack:
        fd = backend.open_lock_file(request.lock_path)
        stack.callback(os.close, fd)
        backend.write_holder(fd, ["uv"])
        with request.lock_path.open("rb") as stream:
            before = stream.read()
        stack.enter_context(_spawn(_METADATA_HOLDER_SCRIPT, request.lock_path, ready))
        _wait_for(ready)
        started = time.monotonic()
        status = backend.read_holder(request.lock_path)
        backend.append_holder(fd, ["uv"])
        elapsed = time.monotonic() - started
        with request.lock_path.open("rb") as stream:
            after = stream.read()
    assert status.state is backend.HolderState.UNREADABLE, (
        "a record under a paused writer must not be read partially"
    )
    assert after == before, "an unserialized update must be skipped, not written"
    assert elapsed < 4.0, f"metadata waits must stay bounded; took {elapsed:.2f}s"
