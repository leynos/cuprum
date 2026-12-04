"""Lifecycle and contention tests for the shared GitHub Actions lease.

These tests exercise bounded-delivery finalization, cross-thread close
contention, paused holders, and the deferred annotation queue. The overlap
module keeps the framing and runner-model contracts; this module drives the
lifecycle seams that decide when a queued annotation may publish.
"""

from __future__ import annotations

import asyncio
import collections
import io
import threading
import time
import typing as typ

import pytest

from cuprum.sinks import SessionOutcome
from cuprum.sinks import _github_actions_lease as lease_module
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _runner,
    _sink,
    _success,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.sinks.github_actions import GitHubActionsSession


class _GatedLog:
    """Block the first write of one selected frame until released."""

    def __init__(self) -> None:
        """Start with no events and no blocked frame."""
        self.events: list[str] = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self.annotations_done = threading.Event()
        self._block_text: str | None = None
        self._lock = threading.Lock()
        self._annotations = 0

    def block_on(self, text: str) -> None:
        """Select the frame write that blocks."""
        self._block_text = text

    def write(self, text: str, /) -> int:
        """Record one write, blocking first on the selected frame."""
        if text == self._block_text and not self.blocked.is_set():
            self.blocked.set()
            self._await_release()
        self._record(text)
        return len(text)

    def _await_release(self) -> None:
        """Wait for the test to release the blocked frame.

        Raises
        ------
        TimeoutError
            If the test does not release the blocked frame.
        """
        if not self.release.wait(timeout=10.0):
            raise TimeoutError

    def _record(self, text: str) -> None:
        """Record the write and signal group completion."""
        with self._lock:
            self.events.append(text)
        if text.startswith("::error "):
            self._record_annotation()
        if text == "::endgroup::\n":
            self.completed.set()

    def _record_annotation(self) -> None:
        """Count an annotation write and signal when both have landed."""
        with self._lock:
            self._annotations += 1
            if self._annotations >= 2:
                self.annotations_done.set()

    def flush(self) -> None:
        """Match the writable text-sink contract."""


class _SignalLog(io.StringIO):
    """Signal when an annotation frame is written."""

    def __init__(self) -> None:
        """Start with no annotation signal."""
        super().__init__()
        self.annotation_written = threading.Event()

    def write(self, text: str, /) -> int:
        """Record the write and signal an annotation frame."""
        written = super().write(text)
        if text.startswith("::error "):
            self.annotation_written.set()
        return written


class _LoopDependentLog:
    """Block one frame until the event loop runs a callback."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        """Record the loop that must progress before the blocked write returns."""
        self._loop = loop
        self._block_text: str | None = None
        self.entered = threading.Event()
        self._release = threading.Event()

    def block_on(self, text: str) -> None:
        """Select the frame write that waits for the event loop."""
        self._block_text = text

    def write(self, text: str, /) -> int:
        """Block the selected frame until the loop can run its callback."""
        if text == self._block_text and not self.entered.is_set():
            self.entered.set()
            self._loop.call_soon_threadsafe(self._release.set)
            if not self._release.wait(timeout=10.0):
                raise TimeoutError
        return len(text)

    def flush(self) -> None:
        """Match the writable text-sink contract."""


def test_open_times_out_behind_an_event_loop_dependent_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled final frame cannot block the event loop indefinitely."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )

    async def scenario() -> None:
        """Close behind a loop-dependent write, then open from the loop."""
        loop = asyncio.get_running_loop()
        log = _LoopDependentLog(loop)
        sink = _sink(typ.cast("typ.IO[str]", log))
        first = _open(sink)
        log.block_on(f"::{first.stop_token}::\n")
        errors: list[BaseException] = []

        def close_first() -> None:
            try:
                first.close(_success())
            except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
                errors.append(error)

        closer = threading.Thread(target=close_first, name="closer")
        closer.start()
        deadline = time.monotonic() + 5.0
        while not log.entered.is_set():
            assert time.monotonic() < deadline, (
                "the final close must reach the blocking frame"
            )
            log.entered.wait(0.001)

        with pytest.raises(TimeoutError):
            _open(sink)

        # The loop is free again, so the close's callback can release its write.
        await asyncio.sleep(0.01)
        await asyncio.to_thread(closer.join, 5.0)
        assert not closer.is_alive(), "the close must finish once the loop runs"
        assert not errors, f"the close must not fail; got {errors!r}"

        replacement = _open(sink)
        replacement.close(_success())

    asyncio.run(scenario())


def test_cross_thread_close_serializes_with_a_concurrent_open() -> None:
    """A close holding the destination lease delays a concurrent new lease."""
    log = _GatedLog()
    sink = _sink(typ.cast("typ.IO[str]", log))
    first = _open(sink)
    second = _open(sink)
    second.close(_success())
    log.block_on(f"::{first.stop_token}::\n")

    errors: list[BaseException] = []

    def close_first() -> None:
        """Close the first session, recording any failure."""
        try:
            first.close(_success())
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    opened: list[GitHubActionsSession] = []

    def open_third() -> None:
        """Open a third session, recording any failure."""
        try:
            opened.append(_open(sink))
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    closer = threading.Thread(target=close_first, name="closer")
    opener = threading.Thread(target=open_third, name="opener")
    try:
        closer.start()
        assert log.blocked.wait(timeout=5.0), (
            "the final close must be blocked inside its release write"
        )
        opener.start()
        opener.join(timeout=0.2)
        assert opener.is_alive(), (
            "the concurrent open must wait for the final close to release the lease"
        )
    finally:
        log.release.set()
        closer.join(timeout=5.0)
        opener.join(timeout=5.0)
    assert not errors, f"the coordinated threads must not fail; got {errors!r}"
    assert not closer.is_alive(), "the closing thread must finish within the join"
    assert not opener.is_alive(), "the opening thread must finish within the join"

    third = opened[0]
    third.close(_success())
    runner = _runner("".join(log.events))
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "group",
        "stop",
        "resume",
        "endgroup",
    ], f"the two leases must frame completely and in order; got {runner.kinds!r}"


class _PausedRelease:
    """Pause a grouped release while it holds the destination lock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install a validate hook that waits for the test's release."""
        self.entered = threading.Event()
        self.release = threading.Event()
        self._original = lease_module._StopCommandLeases._validate_release
        monkeypatch.setattr(
            lease_module._StopCommandLeases,
            "_validate_release",
            staticmethod(self._validate),
        )

    def _validate(self, entry: lease_module._DestinationLease) -> None:
        """Signal entry, wait for the test, then run the real validation.

        Raises
        ------
        TimeoutError
            If the test does not release the paused holder.
        """
        self.entered.set()
        if not self.release.wait(timeout=5.0):
            msg = "the test did not release the paused holder"
            raise TimeoutError(msg)
        self._original(entry)


class _PausedPublish:
    """Pause the final publication after the holder count reaches zero."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install a publish hook that waits for the test's release."""
        self.entered = threading.Event()
        self.release = threading.Event()
        self._original = lease_module._LEASES._publish_release
        monkeypatch.setattr(
            lease_module._LEASES,
            "_publish_release",
            self._publish,
        )

    def _publish(
        self,
        entry: lease_module._DestinationLease,
        closing: tuple[str, ...],
        write: cabc.Callable[[tuple[str, ...]], None],
    ) -> None:
        """Signal entry, wait for the test, then publish for real.

        Raises
        ------
        TimeoutError
            If the test does not release the paused publication.
        """
        self.entered.set()
        if not self.release.wait(timeout=5.0):
            msg = "the test did not release the paused publication"
            raise TimeoutError(msg)
        self._original(entry, closing, write)


class _SignalList(collections.UserList[tuple[str, ...]]):
    """Signal when an annotation is appended to the pending queue."""

    def __init__(self) -> None:
        """Start empty with no append signal."""
        super().__init__()
        self.appended = threading.Event()

    def append(self, item: tuple[str, ...]) -> None:
        """Append the annotation and signal the append."""
        super().append(item)
        self.appended.set()


class _SignalLock:
    """Record an acquire attempt that found the destination lock held."""

    def __init__(self, lock: threading.Lock) -> None:
        """Wrap *lock* and start with no contention signal."""
        self._lock = lock
        self.contended = threading.Event()
        self.acquired_after_contention = threading.Event()

    def acquire(self, *, blocking: bool = True, timeout: float = -1) -> bool:
        """Signal contention, then acquire the wrapped lock."""
        if not self._lock.acquire(blocking=False):
            self.contended.set()
            acquired = self._lock.acquire(blocking=blocking, timeout=timeout)
            if acquired:
                self.acquired_after_contention.set()
            return acquired
        return True

    def release(self) -> None:
        """Release the wrapped lock."""
        self._lock.release()


def _signal_annotations(log: io.StringIO) -> _SignalList:
    """Replace the destination's pending queue with a signalling list."""
    entry = lease_module._LEASES._lookup(log)
    assert entry is not None, "the grouped session must have registered a lease"
    signals = _SignalList()
    with entry.state_lock:
        entry.deferred = typ.cast("list[tuple[str, ...]]", signals)
    return signals


def _signal_lock(destination: object) -> _SignalLock:
    """Replace the destination's publication lock with a signalling wrapper."""
    entry = lease_module._LEASES._lookup(typ.cast("typ.IO[str]", destination))
    assert entry is not None, "the grouped sessions must have registered a lease"
    signal = _SignalLock(entry.lock)
    entry.lock = typ.cast("threading.Lock", signal)
    return signal


def _close_in_thread(
    session: GitHubActionsSession,
    outcome: SessionOutcome,
    errors: list[BaseException],
    name: str,
) -> threading.Thread:
    """Build a thread that closes *session*, recording any failure."""

    def close() -> None:
        """Close the session, recording any failure."""
        try:
            session.close(outcome)
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    return threading.Thread(target=close, name=name)


def _assert_paused_release(value: str, token: str) -> None:
    """Assert one release, one endgroup, and annotations in close order."""
    assert value.count(f"::{token}::") == 1, (
        f"the shared lease must be released exactly once; got {value!r}"
    )
    assert value.count("::endgroup::") == 1, (
        f"the group must be closed exactly once; got {value!r}"
    )
    runner = _runner(value)
    expected = ["group", "stop", "resume", "endgroup", "error", "error"]
    assert runner.kinds == expected, (
        f"both deferred annotations must publish after the release; "
        f"got {runner.kinds!r}"
    )
    titles = [event.properties.get("title") for event in runner.annotations]
    assert titles == ["first", "second"], (
        f"annotations must follow close order; got {titles!r}"
    )
    assert not runner.stopped, "the final state must be resumed"


def test_close_waits_for_a_paused_holder_and_publishes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grouped close keeps its holder share while another close holds the lock."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = io.StringIO()
    first = _open(_sink(log, title="first"))
    second = _open(_sink(log, title="second"))
    pause = _PausedRelease(monkeypatch)
    holder_errors: list[BaseException] = []
    waiter_errors: list[BaseException] = []
    holder = _close_in_thread(first, _failure(), holder_errors, "holder")
    waiter = _close_in_thread(second, _failure(), waiter_errors, "waiter")
    try:
        holder.start()
        assert pause.entered.wait(timeout=5.0), (
            "the first close must pause while holding the destination lock"
        )
        waiter.start()
        waiter.join(timeout=0.2)
        assert waiter.is_alive(), "the waiting close must not abandon its holder share"
    finally:
        pause.release.set()
        holder.join(timeout=5.0)
        waiter.join(timeout=5.0)
    assert not holder_errors, f"the first close must not fail; got {holder_errors!r}"
    assert not waiter_errors, f"the second close must not fail; got {waiter_errors!r}"
    assert not holder.is_alive(), "the holding thread must finish within the join"
    assert not waiter.is_alive(), "the waiting thread must finish within the join"

    _assert_paused_release(log.getvalue(), first.stop_token)


def test_retiring_close_does_not_duplicate_a_queued_annotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submitter that loses the race to a retiring close does not re-enqueue."""
    log = io.StringIO()
    grouped = _open(_sink(log, title="group"))
    annotating = _open(_sink(log, emit_group=False, title="annotation"))
    queued = _signal_annotations(log)
    lock_signal = _signal_lock(log)
    pause = _PausedPublish(monkeypatch)
    errors: list[BaseException] = []
    closer = _close_in_thread(grouped, _success(), errors, "closer")
    annotator = _close_in_thread(
        annotating,
        _failure(),
        errors,
        "annotator",
    )
    try:
        closer.start()
        assert pause.entered.wait(timeout=5.0), (
            "the final close must pause after dropping to zero holders"
        )
        annotator.start()
        assert queued.appended.wait(timeout=5.0), (
            "the annotation must be queued before the final close resumes"
        )
        assert lock_signal.contended.wait(timeout=5.0), (
            "the submitter must contend for the lock before the close resumes"
        )
        assert annotator.is_alive(), (
            "the annotation submitter must wait behind the final close"
        )
    finally:
        pause.release.set()
        if closer.ident is not None:
            closer.join(timeout=5.0)
        if annotator.ident is not None:
            annotator.join(timeout=5.0)
    assert not errors, f"the coordinated closes must not fail; got {errors!r}"
    assert not closer.is_alive(), "the final close must finish within the join"
    assert not annotator.is_alive(), "the submitter must finish within the join"
    assert lock_signal.acquired_after_contention.is_set(), (
        "the submitter must acquire the retired entry rather than time out"
    )

    assert _runner(log.getvalue()).kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
    ], "the annotation must be published exactly once"
    assert log.getvalue().count("::error ") == 1, (
        f"the annotation must not be duplicated; got {log.getvalue()!r}"
    )


def test_annotation_only_close_survives_a_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contended annotation is queued, not lost."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = _SignalLog()
    grouped = _open(_sink(log, title="group"))
    annotating = _open(_sink(log, emit_group=False, title="annotation"))
    pause = _PausedRelease(monkeypatch)
    errors: list[BaseException] = []
    holder = _close_in_thread(grouped, _success(), errors, "holder")
    try:
        holder.start()
        assert pause.entered.wait(timeout=5.0), (
            "the grouped close must pause while holding the destination lock"
        )
        annotating.close(_failure())
    finally:
        pause.release.set()
        holder.join(timeout=5.0)
    assert not errors, f"the grouped close must not fail; got {errors!r}"
    assert not holder.is_alive(), "the grouped close must finish within the join"
    assert log.annotation_written.wait(timeout=5.0), (
        "the retried annotation must be published"
    )

    runner = _runner(log.getvalue())
    assert runner.kinds == ["group", "stop", "resume", "endgroup", "error"], (
        f"the retried annotation must follow the release; got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "annotation",
    ], "the retried annotation must keep its title"


def test_annotation_lock_timeout_with_zero_holders_queues_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero-holder lock timeout leaves the annotation queued for one publish."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = io.StringIO()
    grouped = _open(_sink(log, title="group"))
    annotating = _open(_sink(log, emit_group=False, title="annotation"))
    queued = _signal_annotations(log)
    pause = _PausedPublish(monkeypatch)
    closer_errors: list[BaseException] = []
    closer = _close_in_thread(grouped, _success(), closer_errors, "closer")
    try:
        closer.start()
        assert pause.entered.wait(timeout=5.0), (
            "the final close must pause after dropping to zero holders"
        )
        annotating.close(_failure())
        assert queued.appended.is_set(), (
            "the annotation must remain queued after the lock timeout"
        )
        assert closer.is_alive(), "the final close must still be paused"
    finally:
        pause.release.set()
        if closer.ident is not None:
            closer.join(timeout=5.0)
    assert not closer_errors, f"the final close must not fail; got {closer_errors!r}"
    assert not closer.is_alive(), "the final close must finish within the join"

    assert _runner(log.getvalue()).kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
    ], "the queued annotation must publish exactly once after release"
    assert log.getvalue().count("::error ") == 1, (
        f"the annotation must not be duplicated; got {log.getvalue()!r}"
    )


def test_annotation_queued_during_contention_keeps_close_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An annotation queued before a later close publishes before its annotation."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = io.StringIO()
    first = _open(_sink(log, title="first"))
    second = _open(_sink(log, title="second"))
    annotating = _open(_sink(log, emit_group=False, title="annotation"))
    pause = _PausedRelease(monkeypatch)
    errors: list[BaseException] = []
    holder = _close_in_thread(first, _failure(), errors, "holder")
    waiter = _close_in_thread(second, _failure(), errors, "waiter")
    try:
        holder.start()
        assert pause.entered.wait(timeout=5.0), (
            "the first close must pause while holding the destination lock"
        )
        annotating.close(_failure())
        waiter.start()
        waiter.join(timeout=0.2)
        assert waiter.is_alive(), "the later close must wait for the paused holder"
    finally:
        pause.release.set()
        holder.join(timeout=5.0)
        waiter.join(timeout=5.0)
    assert not errors, f"the coordinated closes must not fail; got {errors!r}"
    assert not holder.is_alive(), "the holding thread must finish within the join"
    assert not waiter.is_alive(), "the waiting thread must finish within the join"

    runner = _runner(log.getvalue())
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
        "error",
        "error",
    ], f"all queued annotations must follow the release; got {runner.kinds!r}"
    titles = [event.properties.get("title") for event in runner.annotations]
    assert titles == ["annotation", "first", "second"], (
        f"annotations must follow close order; got {titles!r}"
    )


class _TimeoutFlushLog(io.StringIO):
    """Raise TimeoutError from flush to model a write timeout."""

    def flush(self) -> None:
        """Fail every flush with a publication timeout."""
        raise TimeoutError


def test_annotation_flush_timeout_propagates_without_duplicate() -> None:
    """An annotation write timeout propagates and is not retried as contention."""
    log = _TimeoutFlushLog()
    annotating = _open(
        _sink(typ.cast("typ.IO[str]", log), emit_group=False, title="annotation"),
    )

    with pytest.raises(TimeoutError):
        annotating.close(_failure())

    assert log.getvalue().count("::error ") == 1, (
        f"the failed annotation must be written once and not retried; "
        f"got {log.getvalue()!r}"
    )
