"""Logging tests for the shared GitHub Actions stop-command lease.

One lease is shared by every session on a destination, so its records must
identify the failing operation and the damage visible at that boundary without
leaking the stop token, annotation text, or frame bodies. The records must
also stay fail-open: a logging handler can never change lease bookkeeping or
mask the exception that failed a publication.
"""

from __future__ import annotations

import contextlib
import io
import logging
import typing as typ

import pytest

from cuprum.sinks._github_actions_lease import _StopCommandLeases
from cuprum.unittests.test_sinks_github_actions_lease_lifecycle import (
    _close_in_thread,
    _GatedLog,
)
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _RecordingLog,
    _runner,
    _sink,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_LOGGER = "cuprum.sinks.github_actions"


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
def _raising_handler() -> cabc.Iterator[None]:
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
    rendered = "\n".join(record.getMessage() for record in _records(caplog))
    assert "::" not in rendered, (
        f"a record must not carry a frame body; got {rendered!r}"
    )
    assert "open-secret" not in rendered, (
        f"a record must not carry an annotation title; got {rendered!r}"
    )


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
    rendered = "\n".join(record.getMessage() for record in _records(caplog))
    assert first.stop_token not in rendered, (
        f"a record must not carry the stop token; got {rendered!r}"
    )
    assert "first" not in rendered, (
        f"a record must not carry the first annotation title; got {rendered!r}"
    )
    assert "second" not in rendered, (
        f"a record must not carry the second annotation title; got {rendered!r}"
    )
    assert "::" not in rendered, (
        f"a record must not carry a frame body; got {rendered!r}"
    )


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
