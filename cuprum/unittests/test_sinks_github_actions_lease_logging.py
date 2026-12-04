"""Logging tests for the shared GitHub Actions stop-command lease.

One lease is shared by every session on a destination, so its records must
identify the failing operation and the damage visible at that boundary without
leaking the stop token, annotation text, or frame bodies.
"""

from __future__ import annotations

import io
import logging
import typing as typ

import pytest

from cuprum.sinks import _github_actions_lease as lease_module
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _RecordingLog,
    _sink,
)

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


def test_failed_opening_reports_the_boundary_without_frame_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed opening names its operation, error type, and destination type."""
    log = _RecordingLog(fail_flush_number=1)

    with (
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
        pytest.raises(BrokenPipeError),
    ):
        _open(_sink(typ.cast("typ.IO[str]", log), title="open-secret"))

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
    """Open, join, release, and retire each appear once with their tallies."""
    log = io.StringIO()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        first = _open(_sink(log, title="first"))
        second = _open(_sink(log, title="second"))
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
    log = _RecordingLog(fail_flush_number=2)

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        first = _open(_sink(typ.cast("typ.IO[str]", log), title="first"))
        second = _open(_sink(typ.cast("typ.IO[str]", log), title="second"))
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
    log = _RecordingLog(fail_flush_number=3)

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        first = _open(_sink(typ.cast("typ.IO[str]", log), title="first"))
        second = _open(_sink(typ.cast("typ.IO[str]", log), title="second"))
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


def test_open_lock_timeout_reports_the_boundary(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bounded open that expires reports the lock boundary and no holder."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.01,
    )
    destination = io.StringIO()
    entry = lease_module._LEASES._entry_for(destination)
    entry.lock.acquire()
    try:
        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER),
            pytest.raises(TimeoutError),
        ):
            _open(_sink(destination))
    finally:
        entry.lock.release()
        lease_module._LEASES._remove(entry)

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
