"""Prove interleaved lock operations admit one non-reentrant holder.

The process-level exclusion tests live in
`test_ci_environment_lock_behaviour.py`. This module explores generated
acquire, release, and marker-reentry orders against real advisory locks held on
separate descriptors. Hypothesis shrinks any order that lets two contenders
hold the lock or starts a command without it.
"""

from __future__ import annotations

import dataclasses as dc
import functools
import os
import pathlib as pth
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import tempfile

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    rule,
    run_state_machine_as_test,
)

from scripts import environment_lock as guard
from scripts import environment_lock_backend as backend
from scripts import environment_lock_marker as marker_guard

posix_only = pytest.mark.skipif(
    os.name == "nt",
    reason="flock contention across separate descriptors is POSIX-specific",
)


@functools.cache
def _dead_pid() -> int:
    """Return a pid that has exited and been reaped."""
    with subprocess.Popen(
        [sys.executable, "-c", "pass"],
    ) as process:
        process.wait()
        return process.pid


@dc.dataclass(slots=True)
class _Clock:
    """A monotonic clock advanced by the fake sleep."""

    now: float = 0.0

    def sleep(self, seconds: float) -> None:
        """Advance the clock without sleeping."""
        self.now += seconds


class _LockMachine(RuleBasedStateMachine):
    """Model contenders, releases, and descendants marked as reentrant."""

    def __init__(self) -> None:
        """Create an isolated lock file and empty model state."""
        super().__init__()
        self._directory = tempfile.mkdtemp(prefix="cuprum-lock-machine-")
        self.lock_path = pth.Path(self._directory) / "environment.lock"
        self._descriptors: dict[int, int] = {}
        self.holders: set[int] = set()
        self.running: set[int] = set()
        self.descendants: dict[int, int] = {}

    def teardown(self) -> None:
        """Release every descriptor and remove the temporary directory."""
        for descriptor in self._descriptors.values():
            os.close(descriptor)
        self._descriptors.clear()
        shutil.rmtree(self._directory)
        super().teardown()

    def _acquire(self, descriptor: int) -> None:
        """Acquire under a fake clock so contention exhausts instantly."""
        clock = _Clock()
        hooks = dc.replace(
            backend.WaitHooks(),
            clock=lambda: clock.now,
            sleep=clock.sleep,
            report=lambda _path, _timeout: None,
        )
        backend.acquire_lock(
            descriptor,
            lock_path=self.lock_path,
            timeout=1.0,
            hooks=hooks,
        )

    @rule(contender=st.integers(min_value=0, max_value=2))
    def acquire(self, contender: int) -> None:
        """Acquire the lock for a free contender or time out first."""
        if contender in self._descriptors:
            return
        descriptor = backend.open_lock_file(self.lock_path)
        try:
            self._acquire(descriptor)
        except backend.LockTimeoutError:
            os.close(descriptor)
            assert self.holders, "a contender timed out with no modelled holder"
            return
        assert not self.holders, (
            f"contender {contender} acquired while {self.holders} held the lock"
        )
        self._descriptors[contender] = descriptor
        self.holders.add(contender)
        self.running.add(contender)

    @rule(contender=st.integers(min_value=0, max_value=2))
    def release(self, contender: int) -> None:
        """Release the holder's descriptor, ending its lock ownership."""
        if contender not in self._descriptors:
            return
        os.close(self._descriptors.pop(contender))
        self.holders.discard(contender)
        self.running.discard(contender)
        self.descendants.pop(contender, None)

    @rule(contender=st.integers(min_value=0, max_value=2))
    def reenter(self, contender: int) -> None:
        """Run a marked descendant under the holder without reacquiring."""
        if contender not in self.holders:
            return
        request = guard.LockRequest(
            worktree=pth.Path("/worktree"),
            lock_path=self.lock_path,
        )
        holder = self._descriptors[contender]
        backend.write_holder(holder, ["uv", "run", "pytest"])
        identity = os.path.normcase(str(self.lock_path))
        marker = {guard.MARKER_ENV: f"{identity}:{os.getpid()}:{holder}"}
        stale = {guard.MARKER_ENV: f"{identity}:{_dead_pid()}:1"}
        assert marker_guard._marker_matches(marker, request), (
            "the inherited marker must identify the live holder"
        )
        assert not marker_guard._marker_matches(stale, request), (
            "a marker from an exited owner must not re-enter"
        )
        assert not marker_guard._marker_matches({}, request), (
            "an unmarked process must not look reentrant"
        )
        self.descendants[contender] = self.descendants.get(contender, 0) + 1

    @invariant()
    def at_most_one_holder(self) -> None:
        """Require a single non-reentrant holder at every step."""
        assert len(self.holders) <= 1, f"multiple holders: {self.holders}"

    @invariant()
    def commands_run_only_under_the_lock(self) -> None:
        """Require every started command to belong to the current holder."""
        assert self.running <= self.holders, (
            f"commands ran without the lock: {sorted(self.running - self.holders)}"
        )
        assert not self.descendants or self.holders, (
            "marked descendants ran after the holder released"
        )


@posix_only
def test_interleaved_lock_operations_admit_one_holder() -> None:
    """Generated orders never share the lock or start an unguarded command."""
    run_state_machine_as_test(
        _LockMachine,
        settings=settings(
            max_examples=25,
            stateful_step_count=30,
            deadline=None,
        ),
    )


def test_a_lock_probe_reports_free_without_retaining_ownership(
    tmp_path: pth.Path,
) -> None:
    """A free-lock probe says FREE and leaves no lock held afterwards."""
    lock = tmp_path / "environment.lock"
    probe = backend.probe_lock(lock)
    assert probe.state is backend.LockState.FREE, (
        "an uncontended lock must probe as free"
    )
    assert backend.try_hold_lock(lock), (
        "the probe must release the lock it acquired, so it is acquirable again"
    )


def test_a_lock_probe_reports_contention(tmp_path: pth.Path) -> None:
    """A held lock probes as CONTENDED rather than free or error."""
    lock = tmp_path / "environment.lock"
    fd = backend.open_lock_file(lock)
    try:
        backend.acquire_lock(fd, lock_path=lock, timeout=0)
        probe = backend.probe_lock(lock)
        assert probe.state is backend.LockState.CONTENDED, (
            "a held lock must probe as contended"
        )
        assert not backend.try_hold_lock(lock), (
            "the boolean view must report a held lock as not free"
        )
    finally:
        os.close(fd)


def test_a_lock_probe_attaches_an_io_failure(tmp_path: pth.Path) -> None:
    """An unreadable lock path reports ERROR with the failure, not contention."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("occupied", encoding="utf-8")
    probe = backend.probe_lock(blocker / "environment.lock")
    assert probe.state is backend.LockState.ERROR, (
        "an unreadable lock must report an error rather than contention"
    )
    assert isinstance(probe.error, OSError), "the probe must attach the failure"
