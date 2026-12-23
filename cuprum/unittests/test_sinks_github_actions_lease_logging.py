"""Logging tests for the shared GitHub Actions stop-command lease.

One lease is shared by every session on a destination, so its records must
identify the failing operation and the damage visible at that boundary without
leaking the stop token, annotation text, or frame bodies. The records must
also stay fail-open: a logging handler can never change lease bookkeeping or
mask the exception that failed a publication.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import threading
import time
import typing as typ

import pytest

from cuprum.sinks._github_actions_lease import _StopCommandLeases
from cuprum.sinks._github_actions_lease_log import _Failure, _Transition
from cuprum.unittests.test_sinks_github_actions_lease_lifecycle import (
    _close_in_thread,
    _ContendedLease,
    _GatedLog,
)
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _RecordingLog,
    _runner,
    _sink,
    _success,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_LOGGER = "cuprum.sinks.github_actions"

_STANDARD_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "asctime",
    "message",
}
_LEASE_RECORD_FIELDS = frozenset({
    "destination_type",
    "dropped_annotations",
    "error_category",
    "event",
    "holders",
    "operation",
    "pending_annotations",
})


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the records captured from the sink's logger."""
    return [record for record in caplog.records if record.name == _LOGGER]


def _failed_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the captured lease-failure warnings."""
    return [
        record
        for record in _records(caplog)
        if record.__dict__.get("event") == "cuprum.github_actions_lease_failed"
    ]


def _transition_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the captured lease-transition records."""
    return [
        record
        for record in _records(caplog)
        if record.__dict__.get("event") == "cuprum.github_actions_lease_transition"
    ]


class _RaisingHandler(logging.Handler):
    """Raise from a logging call so the fail-open guard is exercised."""

    def emit(self, record: logging.LogRecord) -> None:
        """Never reached: *handle* raises first."""
        raise RuntimeError

    def handle(self, record: logging.LogRecord) -> bool:
        """Raise out of the logging call rather than swallowing the failure."""
        raise RuntimeError


@contextlib.contextmanager
def _raising_handler() -> cabc.Generator[None, None, None]:
    """Attach a handler that fails every debug and warning record."""
    logger = logging.getLogger(_LOGGER)
    handler = _RaisingHandler()
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def _assert_records_omit(
    caplog: pytest.LogCaptureFixture,
    markers: tuple[str, ...],
) -> None:
    """Assert no lease record field or rendered message carries *markers*."""
    for record in _records(caplog):
        fields = set(record.__dict__) - _STANDARD_RECORD_FIELDS
        assert fields <= _LEASE_RECORD_FIELDS, (
            f"a lease record must carry only lease fields; got {fields!r}"
        )
        rendered = record.getMessage()
        structured = "\n".join(repr(record.__dict__[name]) for name in fields)
        for marker in markers:
            assert marker not in rendered, (
                f"{marker!r} must not reach a rendered record; got {rendered!r}"
            )
            assert marker not in structured, (
                f"{marker!r} must not reach a structured field; got {structured!r}"
            )


def test_failed_opening_reports_the_boundary_without_frame_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed opening names its operation, error type, and destination type."""
    registry = _StopCommandLeases()
    log = _RecordingLog(fail_flush_number=1)

    with (
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
        pytest.raises(BrokenPipeError),
    ):
        _open(_sink(typ.cast("typ.IO[str]", log), title="open-secret", leases=registry))

    (failure,) = _failed_records(caplog)
    assert failure.__dict__["operation"] == "open", (
        f"the warning must name the failing operation; got {failure.__dict__!r}"
    )
    assert failure.__dict__["error_category"] == "BrokenPipeError", (
        f"the warning must record the exception type; got {failure.__dict__!r}"
    )
    assert failure.__dict__["holders"] == 0, (
        f"a failed opening has no holder; got {failure.__dict__!r}"
    )
    assert failure.__dict__["dropped_annotations"] == 0, (
        f"a failed opening has no queued annotation; got {failure.__dict__!r}"
    )
    assert failure.__dict__["destination_type"] == "_RecordingLog", (
        f"the warning must record the destination type; got {failure.__dict__!r}"
    )
    _assert_records_omit(caplog, ("::", "open-secret"))


def test_transitions_report_holder_counts_and_destination_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Open, join, both releases, and retire appear once with their tallies."""
    registry = _StopCommandLeases()
    log = io.StringIO()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        first = _open(_sink(log, title="first", leases=registry))
        second = _open(_sink(log, title="second", leases=registry))
        first.close(_failure())
        second.close(_failure())

    transitions = [
        (
            record.__dict__["operation"],
            record.__dict__["holders"],
            record.__dict__["pending_annotations"],
            record.__dict__["destination_type"],
        )
        for record in _transition_records(caplog)
    ]
    assert transitions == [
        ("open", 1, 0, "StringIO"),
        ("join", 2, 0, "StringIO"),
        ("release", 1, 1, "StringIO"),
        ("release", 0, 2, "StringIO"),
        ("retire", 0, 0, "StringIO"),
    ], f"the lease must report every transition once; got {transitions!r}"
    _assert_records_omit(caplog, (first.stop_token, "first", "second", "::"))


def test_failed_release_reports_the_dropped_annotations(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed closing write reports both queued annotations as dropped."""
    registry = _StopCommandLeases()
    log = _RecordingLog(fail_flush_number=2)

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        first = _open(
            _sink(typ.cast("typ.IO[str]", log), title="first", leases=registry)
        )
        second = _open(
            _sink(typ.cast("typ.IO[str]", log), title="second", leases=registry)
        )
        first.close(_failure())
        with pytest.raises(BrokenPipeError):
            second.close(_failure())

    (failure,) = _failed_records(caplog)
    assert failure.__dict__["operation"] == "release", (
        f"the warning must name the release boundary; got {failure.__dict__!r}"
    )
    assert failure.__dict__["error_category"] == "BrokenPipeError", (
        f"the warning must record the exception type; got {failure.__dict__!r}"
    )
    assert failure.__dict__["holders"] == 0, (
        f"the final release has no remaining holder; got {failure.__dict__!r}"
    )
    assert failure.__dict__["dropped_annotations"] == 2, (
        f"both queued annotations must be reported as dropped; got {failure.__dict__!r}"
    )


def test_failed_annotation_drain_reports_the_remaining_annotation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drain failure reports the still-queued annotation as dropped."""
    registry = _StopCommandLeases()
    log = _RecordingLog(fail_flush_number=3)

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        first = _open(
            _sink(typ.cast("typ.IO[str]", log), title="first", leases=registry)
        )
        second = _open(
            _sink(typ.cast("typ.IO[str]", log), title="second", leases=registry)
        )
        first.close(_failure())
        with pytest.raises(BrokenPipeError):
            second.close(_failure())

    (failure,) = _failed_records(caplog)
    assert failure.__dict__["operation"] == "annotate", (
        f"a drain failure must name the annotation boundary; got {failure.__dict__!r}"
    )
    assert failure.__dict__["dropped_annotations"] == 1, (
        f"only the unpublished annotation is dropped; got {failure.__dict__!r}"
    )


def test_open_lock_timeout_reports_no_dropped_annotations(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bounded open that expires reports no drops for the queued annotations."""
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = _GatedLog()
    destination = typ.cast("typ.IO[str]", log)
    first = _open(_sink(destination, title="first", leases=registry))
    second = _open(_sink(destination, title="second", leases=registry))
    first.close(_failure())
    log.block_on(f"::{first.stop_token}::\n")
    errors: list[BaseException] = []
    closer = _close_in_thread(second, _failure(), errors, "closer")
    try:
        closer.start()
        assert log.blocked.wait(timeout=5.0), (
            "the final close must block inside its release write"
        )
        with pytest.raises(TimeoutError):
            _open(_sink(destination, leases=registry))
    finally:
        log.release.set()
        if closer.ident is not None:
            closer.join(timeout=5.0)
    assert not errors, f"the blocked close must not fail; got {errors!r}"
    assert not closer.is_alive(), "the blocked close must finish within the join"

    (failure,) = _failed_records(caplog)
    assert failure.__dict__["operation"] == "acquire_lock", (
        f"the timeout must name the lock boundary; got {failure.__dict__!r}"
    )
    assert failure.__dict__["error_category"] == "TimeoutError", (
        f"the timeout must be classified by type; got {failure.__dict__!r}"
    )
    assert failure.__dict__["holders"] == 0, (
        f"the timed-out open never became a holder; got {failure.__dict__!r}"
    )
    assert failure.__dict__["dropped_annotations"] == 0, (
        f"a timed-out open drops nothing; got {failure.__dict__!r}"
    )
    assert log.annotations_done.wait(timeout=5.0), (
        "both queued annotations must still publish after the timeout"
    )
    assert _runner("".join(log.events)).kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
        "error",
    ], "the timeout must not discard the queued annotations"


def test_a_raising_handler_does_not_change_lease_bookkeeping() -> None:
    """A handler failure cannot leave a phantom holder behind."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = io.StringIO()

    with _raising_handler():
        first = _open(_sink(log, title="first", leases=registry))
        second = _open(_sink(log, title="second", leases=registry))
        first.close(_failure())
        second.close(_failure())

    runner = _runner(log.getvalue())
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
        "error",
    ], f"a raising handler must not alter the framed output; got {runner.kinds!r}"


def test_a_raising_handler_does_not_mask_a_publication_failure() -> None:
    """A handler failure cannot replace the exception that failed the write."""
    registry = _StopCommandLeases()
    log = _RecordingLog(fail_flush_number=2)

    with _raising_handler():
        first = _open(
            _sink(typ.cast("typ.IO[str]", log), title="first", leases=registry)
        )
        second = _open(
            _sink(typ.cast("typ.IO[str]", log), title="second", leases=registry)
        )
        first.close(_failure())
        with pytest.raises(BrokenPipeError):
            second.close(_failure())


class _RecordingObserver:
    """Record lease events without involving a logging handler."""

    def __init__(self) -> None:
        """Start with no recorded events."""
        self.events: list[_Transition | _Failure] = []

    def record(self, event: _Transition | _Failure) -> None:
        """Record one lease event."""
        self.events.append(event)


def test_an_injected_observer_receives_captured_events() -> None:
    """An injected observer receives the same events the logger would report."""
    observer = _RecordingObserver()
    registry = _StopCommandLeases(observer=observer)
    log = io.StringIO()

    first = _open(_sink(log, title="first", leases=registry))
    second = _open(_sink(log, title="second", leases=registry))
    first.close(_failure())
    second.close(_failure())

    transitions = [event for event in observer.events if isinstance(event, _Transition)]
    operations = [event.operation for event in transitions]
    assert operations == ["open", "join", "release", "release", "retire"], (
        f"the observer must see every transition; got {operations!r}"
    )
    assert [(event.holders, event.pending) for event in transitions] == [
        (1, 0),
        (2, 0),
        (1, 1),
        (0, 2),
        (0, 0),
    ], "the observer must see the captured holder and queue counts"
    assert not [e for e in observer.events if isinstance(e, _Failure)], (
        "a clean close must not report a failure"
    )


class _ReentrantHandler(logging.Handler):
    """Run a one-shot action on the first record, then stay inert."""

    def __init__(self, action: cabc.Callable[[], None]) -> None:
        """Record the action and the level that enables it."""
        super().__init__(level=logging.DEBUG)
        self._action: cabc.Callable[[], None] | None = action
        self.ran = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        """Run the action once, on the record that triggers it."""
        action, self._action = self._action, None
        if action is not None:
            action()
            self.ran.set()


def test_a_reentrant_handler_does_not_deadlock() -> None:
    """Closing another session from a handler must not re-enter a held lock."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = io.StringIO()
    outer = _open(_sink(log, emit_group=False, title="outer", leases=registry))
    nested = _open(_sink(log, emit_group=False, title="nested", leases=registry))
    handler = _ReentrantHandler(lambda: nested.close(_failure()))
    logger = logging.getLogger(_LOGGER)
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        outer.close(_failure())
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    assert handler.ran.is_set(), "the nested close must run inside the handler"
    runner = _runner(log.getvalue())
    assert runner.kinds == ["error", "error"], (
        f"both annotations must publish exactly once; got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "outer",
        "nested",
    ], "the annotations must keep their close order"


class _RaisingObserver:
    """Record each event and raise, proving the coordinator's guard."""

    def __init__(self, error_type: type[BaseException]) -> None:
        """Start with no recorded events and the exception to raise."""
        self.error_type = error_type
        self.operations: list[str] = []

    def record(self, event: _Transition | _Failure) -> None:
        """Record the operation, then raise like a broken observer."""
        self.operations.append(event.operation)
        raise self.error_type


@pytest.mark.parametrize(
    "error_type",
    [RuntimeError, asyncio.CancelledError],
    ids=["runtime-error", "cancelled-error"],
)
def test_a_raising_observer_cannot_strand_a_join_holder(
    error_type: type[BaseException],
) -> None:
    """A raising join observer must not leave a holder that blocks the gate."""
    registry = _StopCommandLeases(observer=_RaisingObserver(error_type))
    log = io.StringIO()

    first = _open(_sink(log, title="first", leases=registry))
    second = _open(_sink(log, title="second", leases=registry))
    first.close(_failure())
    second.close(_failure())
    fresh = _open(_sink(log, title="third", leases=registry))
    fresh.close(_success())

    runner = _runner(log.getvalue())
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
        "error",
        "group",
        "stop",
        "resume",
        "endgroup",
    ], (
        "the exhausted lease must release and a fresh lease must open; "
        f"got {runner.kinds!r}"
    )


@pytest.mark.parametrize(
    "error_type",
    [RuntimeError, asyncio.CancelledError],
    ids=["runtime-error", "cancelled-error"],
)
def test_a_raising_observer_cannot_abandon_a_contended_release(
    error_type: type[BaseException],
) -> None:
    """A raising contend observer must not stop the release from waiting."""
    observer = _RaisingObserver(error_type)
    lease = _ContendedLease(
        _StopCommandLeases(acquire_timeout_s=0.05, observer=observer)
    )
    try:
        lease.start()
        lease.start_release()
        deadline = time.monotonic() + 5.0
        while "contend" not in observer.operations:
            assert time.monotonic() < deadline, (
                "the release must record contention before it waits"
            )
            time.sleep(0.01)
        lease.releaser.join(timeout=0.2)
        assert lease.releaser.is_alive(), (
            "a raising observer must not let the release abandon its share"
        )
    finally:
        lease.finish()
    lease.assert_completed()


@pytest.mark.parametrize(
    "error_type",
    [RuntimeError, asyncio.CancelledError],
    ids=["runtime-error", "cancelled-error"],
)
def test_a_raising_observer_cannot_hide_a_publication_failure(
    error_type: type[BaseException],
) -> None:
    """A raising failure observer must not replace the original exception."""
    registry = _StopCommandLeases(observer=_RaisingObserver(error_type))
    log = _RecordingLog(fail_flush_number=2)

    first = _open(_sink(typ.cast("typ.IO[str]", log), title="first", leases=registry))
    second = _open(_sink(typ.cast("typ.IO[str]", log), title="second", leases=registry))
    first.close(_failure())
    with pytest.raises(BrokenPipeError):
        second.close(_failure())

    fresh = _open(_sink(typ.cast("typ.IO[str]", log), title="third", leases=registry))
    assert fresh.stop_token != first.stop_token, (
        "the failed lease must retire so a fresh lease can open"
    )
    fresh.close(_success())
