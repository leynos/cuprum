"""Bounded-delivery finalization tests for the shared GitHub Actions lease.

These tests drive `_SinkBracket.close_bounded` with one and two grouped
holders, asserting the caller's grace, the daemon close completion, and the
deferred annotations published in close order. The destination gates its own
release write, so the pause belongs to the injected destination.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import time
import typing as typ

from cuprum._bounded_delivery import _DeliveryWorker
from cuprum._sink_lifecycle import _SinkBracket
from cuprum.sinks._github_actions_lease import _StopCommandLeases
from cuprum.unittests.test_sinks_github_actions_lease_lifecycle import _GatedLog
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _runner,
    _sink,
    _success,
)

if typ.TYPE_CHECKING:
    import pytest

    from cuprum.sinks import SessionOutcome
    from cuprum.sinks.github_actions import GitHubActionsSession


@dc.dataclass(slots=True)
class _CloseSignals:
    """Signal when a session's close starts and finishes."""

    started: threading.Event = dc.field(default_factory=threading.Event)
    done: threading.Event = dc.field(default_factory=threading.Event)


def _signal_close(
    monkeypatch: pytest.MonkeyPatch,
    session: GitHubActionsSession,
) -> _CloseSignals:
    """Signal when *session.close* starts and finishes."""
    signals = _CloseSignals()
    original = session.close

    def close(outcome: SessionOutcome) -> None:
        """Signal start, close the session, then signal completion."""
        signals.started.set()
        original(outcome)
        signals.done.set()

    monkeypatch.setattr(session, "close", close)
    return signals


def _attach_started_worker(
    bracket: _SinkBracket, log: _GatedLog, request: pytest.FixtureRequest
) -> None:
    """Give the already-open session an admitted owner for finalization."""
    worker = _DeliveryWorker({}, 128)

    def cleanup() -> None:
        """Release gates before retiring every successfully launched owner."""
        log.release.set()
        if worker.has_worker:
            bracket.close_bounded(outcome=_success())
            worker.close(0)
            thread = worker.require_thread()
            thread.join(5)
            assert not thread.is_alive(), "the finalization owner must exit"

    request.addfinalizer(cleanup)
    worker.start()
    bracket.attach_worker(worker)


def test_bounded_delivery_two_holders_finish_after_grace(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Bounded closes from two holders complete after the grace in close order."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = _GatedLog()
    destination = typ.cast("typ.IO[str]", log)
    first = _open(_sink(destination, title="first", leases=registry))
    second = _open(_sink(destination, title="second", leases=registry))
    first_signals = _signal_close(monkeypatch, first)
    second_signals = _signal_close(monkeypatch, second)
    first_bracket = _SinkBracket(
        session=first,
        bounded_delivery=True,
        delivery_grace_s=0.05,
    )
    second_bracket = _SinkBracket(
        session=second,
        bounded_delivery=True,
        delivery_grace_s=0.05,
    )
    for holder in (first_bracket, second_bracket):
        _attach_started_worker(holder, log, request)
    log.block_on(f"::{first.stop_token}::\n")

    first_bracket.close_bounded(outcome=_failure())
    assert first_signals.done.wait(timeout=5.0), (
        "the first holder must drop its share before the final close publishes"
    )
    second_bracket.close_bounded(outcome=_failure())
    assert second_signals.started.wait(timeout=5.0), (
        "the second daemon must start its close"
    )
    assert log.blocked.wait(timeout=5.0), (
        "the final close must block inside its release write"
    )
    assert not second_signals.done.is_set(), (
        "the second close must wait for the destination write"
    )
    assert not log.completed.is_set(), (
        "the final frame must still be blocked at the grace"
    )
    log.release.set()
    assert second_signals.done.wait(timeout=5.0), "the second daemon close must finish"
    assert log.completed.wait(timeout=5.0), (
        "the final close must finish after the frame is released"
    )
    assert log.annotations_done.wait(timeout=5.0), (
        "both deferred annotations must be written before completion"
    )

    runner = _runner("".join(log.events))
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
        "error",
    ], (
        "both deferred annotations must follow the release; "
        f"got {runner.kinds!r} from {log.events!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "first",
        "second",
    ], "bounded closes must preserve close order"
    assert first_bracket.session is None, "the first bracket must take its session"
    assert second_bracket.session is None, "the second bracket must take its session"


def test_bounded_delivery_close_finishes_after_its_grace(
    request: pytest.FixtureRequest,
) -> None:
    """A bounded close returns at the grace and later releases the lease."""
    registry = _StopCommandLeases(acquire_timeout_s=0.05)
    log = _GatedLog()
    session = _open(_sink(typ.cast("typ.IO[str]", log), leases=registry))
    log.block_on(f"::{session.stop_token}::\n")
    bracket = _SinkBracket(
        session=session,
        bounded_delivery=True,
        delivery_grace_s=0.05,
    )

    started = time.monotonic()
    _attach_started_worker(bracket, log, request)
    bracket.close_bounded(outcome=_success())
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, (
        f"the bounded close must return at the grace; waited {elapsed:.3f}s"
    )
    assert log.blocked.wait(timeout=1.0), (
        "the daemon close must reach the blocked terminal frame"
    )
    assert not log.completed.is_set(), (
        "the terminal frame must still be blocked at the grace"
    )
    log.release.set()
    assert log.completed.wait(timeout=5.0), (
        "the daemon close must finish after the frame is released"
    )
    runner = _runner("".join(log.events))
    assert runner.kinds == ["group", "stop", "resume", "endgroup"], (
        f"the lease must release exactly once after the grace; got {runner.kinds!r}"
    )
    assert bracket.session is None, "the bracket must have taken its session"
