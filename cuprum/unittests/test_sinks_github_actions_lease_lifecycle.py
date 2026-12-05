"""Lifecycle and contention tests for the shared GitHub Actions lease.

These tests drive the sink and session API with an injected lease registry.
Where a test needs to pause a holder, the destination gates its own frame
write, so the pause belongs to the injected destination rather than to a
private coordinator hook. The overlap module keeps the framing and runner
contracts; this module covers bounded delivery, contention, deferred
annotations, and failure propagation.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
import typing as typ

import pytest

from cuprum.sinks._github_actions_lease import _StopCommandLeases
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _runner,
    _sink,
    _success,
)

_LOGGER = "cuprum.sinks.github_actions"

if typ.TYPE_CHECKING:
    from cuprum.sinks import SessionOutcome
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


class _TimeoutFlushLog(io.StringIO):
    """Raise TimeoutError from flush to model a write timeout."""

    def flush(self) -> None:
        """Fail every flush with a publication timeout."""
        raise TimeoutError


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


def _wait_for_operation(
    caplog: pytest.LogCaptureFixture,
    operation: str,
    *,
    timeout: float = 5.0,
) -> None:
    """Wait until the lease logs *operation* in this test."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(
            record.name == _LOGGER and record.__dict__.get("operation") == operation
            for record in caplog.records
        ):
            return
        time.sleep(0.01)
    msg = f"the lease did not record the {operation} transition"
    raise AssertionError(msg)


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


def test_open_times_out_behind_an_event_loop_dependent_close() -> None:
    """A stalled final frame cannot block the event loop indefinitely."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)

    async def scenario() -> None:
        """Close behind a loop-dependent write, then open from the loop."""
        loop = asyncio.get_running_loop()
        log = _LoopDependentLog(loop)
        sink = _sink(typ.cast("typ.IO[str]", log), leases=registry)
        first = _open(sink)
        log.block_on(f"::{first.stop_token}::\n")
        errors: list[BaseException] = []
        closer = _close_in_thread(first, _success(), errors, "closer")
        closer.start()
        deadline = time.monotonic() + 5.0
        while not log.entered.is_set():
            assert time.monotonic() < deadline, (
                "the final close must reach the blocking frame"
            )
            log.entered.wait(0.001)

        with pytest.raises(TimeoutError):
            _open(_sink(typ.cast("typ.IO[str]", log), leases=registry))

        # The loop is free again, so the close's callback can release its write.
        await asyncio.sleep(0.01)
        await asyncio.to_thread(closer.join, 5.0)
        assert not closer.is_alive(), "the close must finish once the loop runs"
        assert not errors, f"the close must not fail; got {errors!r}"

        replacement = _open(_sink(typ.cast("typ.IO[str]", log), leases=registry))
        replacement.close(_success())

    asyncio.run(scenario())


def test_cross_thread_close_serializes_with_a_concurrent_open() -> None:
    """A close holding the destination lease delays a concurrent new lease."""
    registry = _StopCommandLeases()
    log = _GatedLog()
    first = _open(_sink(typ.cast("typ.IO[str]", log), leases=registry))
    second = _open(_sink(typ.cast("typ.IO[str]", log), leases=registry))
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
            opened.append(_open(_sink(typ.cast("typ.IO[str]", log), leases=registry)))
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


def test_grouped_release_waits_for_a_blocked_opening() -> None:
    """A grouped release ignores the bounded wait and publishes after the opening."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    destination = io.StringIO()
    events: list[str] = []
    events_lock = threading.Lock()
    opening = threading.Event()
    release_opening = threading.Event()
    tokens: list[str] = []
    errors: list[BaseException] = []

    def write(frames: tuple[str, ...]) -> None:
        """Record one complete frame block."""
        with events_lock:
            events.append("".join(frames))

    def opening_write(frames: tuple[str, ...]) -> None:
        """Block the opening block until the test releases it."""
        opening.set()
        if not release_opening.wait(timeout=5.0):
            raise TimeoutError
        write(frames)

    def acquire() -> None:
        """Open the lease, recording any failure."""
        try:
            tokens.append(
                registry.acquire(
                    destination,
                    "token",
                    opening=("::group::group\n", "::stop-commands::token\n"),
                    write=opening_write,
                )
            )
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    def release() -> None:
        """Release the lease, recording any failure."""
        try:
            registry.release(
                destination,
                closing=("::token::\n", "::endgroup::\n"),
                annotation=None,
                write=write,
            )
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    acquirer = threading.Thread(target=acquire, name="acquirer")
    releaser = threading.Thread(target=release, name="releaser")
    try:
        acquirer.start()
        assert opening.wait(timeout=5.0), "the opening write must block"
        releaser.start()
        releaser.join(timeout=0.2)
        assert releaser.is_alive(), (
            "a grouped release must not abandon its holder share after the bound"
        )
    finally:
        release_opening.set()
        acquirer.join(timeout=5.0)
        releaser.join(timeout=5.0)
    assert not errors, f"the coordinated threads must not fail; got {errors!r}"
    assert not acquirer.is_alive(), "the acquirer must finish within the join"
    assert not releaser.is_alive(), "the releaser must finish within the join"
    assert tokens == ["token"], f"the lease must open once; got {tokens!r}"
    assert events == [
        "::group::group\n::stop-commands::token\n",
        "::token::\n::endgroup::\n",
    ], f"the release must publish after the opening; got {events!r}"


def test_annotation_only_close_defers_behind_a_blocked_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A contended annotation is queued behind the final close, not lost."""
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = _GatedLog()
    grouped = _open(_sink(typ.cast("typ.IO[str]", log), title="group", leases=registry))
    annotating = _open(
        _sink(
            typ.cast("typ.IO[str]", log),
            emit_group=False,
            title="annotation",
            leases=registry,
        )
    )
    log.block_on(f"::{grouped.stop_token}::\n")
    errors: list[BaseException] = []
    closer = _close_in_thread(grouped, _success(), errors, "closer")
    try:
        closer.start()
        assert log.blocked.wait(timeout=5.0), (
            "the final close must block inside its release write"
        )
        annotating.close(_failure())
    finally:
        log.release.set()
        if closer.ident is not None:
            closer.join(timeout=5.0)
    assert not errors, f"the grouped close must not fail; got {errors!r}"
    assert not closer.is_alive(), "the grouped close must finish within the join"

    _wait_for_operation(caplog, "defer")
    runner = _runner("".join(log.events))
    assert runner.kinds == ["group", "stop", "resume", "endgroup", "error"], (
        f"the deferred annotation must follow the release; got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "annotation",
    ], "the deferred annotation must keep its title"


def test_retiring_close_does_not_duplicate_a_queued_annotation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A submitter that loses the race to a retiring close does not re-enqueue."""
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    registry = _StopCommandLeases()
    log = _GatedLog()
    grouped = _open(_sink(typ.cast("typ.IO[str]", log), title="group", leases=registry))
    annotating = _open(
        _sink(
            typ.cast("typ.IO[str]", log),
            emit_group=False,
            title="annotation",
            leases=registry,
        )
    )
    log.block_on(f"::{grouped.stop_token}::\n")
    errors: list[BaseException] = []
    closer = _close_in_thread(grouped, _success(), errors, "closer")
    annotator = _close_in_thread(annotating, _failure(), errors, "annotator")
    try:
        closer.start()
        assert log.blocked.wait(timeout=5.0), (
            "the final close must block inside its release write"
        )
        annotator.start()
        _wait_for_operation(caplog, "queue")
        assert annotator.is_alive(), (
            "the submitter must wait behind the final close's publication"
        )
    finally:
        log.release.set()
        if closer.ident is not None:
            closer.join(timeout=5.0)
        if annotator.ident is not None:
            annotator.join(timeout=5.0)
    assert not errors, f"the coordinated closes must not fail; got {errors!r}"
    assert not closer.is_alive(), "the final close must finish within the join"
    assert not annotator.is_alive(), "the submitter must finish within the join"
    _wait_for_operation(caplog, "abandon")

    assert _runner("".join(log.events)).kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
    ], "the annotation must be published exactly once"
    assert "".join(log.events).count("::error ") == 1, (
        f"the annotation must not be duplicated; got {log.events!r}"
    )


def test_annotation_queued_during_contention_keeps_close_order() -> None:
    """Annotations queue in close order while a blocked close holds the lease."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = _GatedLog()
    destination = typ.cast("typ.IO[str]", log)
    first = _open(_sink(destination, title="first", leases=registry))
    second = _open(_sink(destination, title="second", leases=registry))
    annotating = _open(
        _sink(destination, emit_group=False, title="annotation", leases=registry)
    )
    first.close(_failure())
    log.block_on(f"::{first.stop_token}::\n")
    errors: list[BaseException] = []
    closer = _close_in_thread(second, _failure(), errors, "closer")
    try:
        closer.start()
        assert log.blocked.wait(timeout=5.0), (
            "the final close must block inside its release write"
        )
        annotating.close(_failure())
    finally:
        log.release.set()
        if closer.ident is not None:
            closer.join(timeout=5.0)
    assert not errors, f"the coordinated closes must not fail; got {errors!r}"
    assert not closer.is_alive(), "the final close must finish within the join"

    runner = _runner("".join(log.events))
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
    assert titles == ["first", "second", "annotation"], (
        f"annotations must follow close order; got {titles!r}"
    )


def test_annotation_flush_timeout_propagates_without_duplicate() -> None:
    """An annotation write timeout propagates and is not retried as contention."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = _TimeoutFlushLog()
    annotating = _open(
        _sink(
            typ.cast("typ.IO[str]", log),
            emit_group=False,
            title="annotation",
            leases=registry,
        ),
    )

    with pytest.raises(TimeoutError):
        annotating.close(_failure())

    assert log.getvalue().count("::error ") == 1, (
        f"the failed annotation must be written once and not retried; "
        f"got {log.getvalue()!r}"
    )
