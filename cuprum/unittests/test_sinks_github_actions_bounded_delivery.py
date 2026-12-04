"""Bounded-delivery finalization tests for the shared GitHub Actions lease.

These tests drive `_SinkBracket.close_bounded` with one and two grouped
holders, asserting the caller's grace, the daemon close completion, and the
deferred annotations published in close order.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import time
import typing as typ

from cuprum._sink_lifecycle import _SinkBracket
from cuprum.unittests.test_sinks_github_actions_lease_lifecycle import (
    _GatedLog,
    _PausedRelease,
    _signal_lock,
)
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


def test_bounded_delivery_two_holders_finish_after_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded closes from two holders complete after the grace in close order."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = _GatedLog()
    first = _open(_sink(typ.cast("typ.IO[str]", log), title="first"))
    second = _open(_sink(typ.cast("typ.IO[str]", log), title="second"))
    first_signals = _signal_close(monkeypatch, first)
    second_signals = _signal_close(monkeypatch, second)
    lock_signal = _signal_lock(log)
    pause = _PausedRelease(monkeypatch)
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

    first_bracket.close_bounded(outcome=_failure())
    assert pause.entered.wait(timeout=5.0), (
        "the first daemon must pause while holding the destination lock"
    )
    assert first_signals.started.is_set(), "the first daemon must start its close"
    assert not first_signals.done.is_set(), "the first close must still be paused"
    second_bracket.close_bounded(outcome=_failure())
    assert second_signals.started.wait(timeout=5.0), (
        "the second daemon must start its close"
    )
    assert lock_signal.contended.wait(timeout=5.0), (
        "the second close must contend for the destination lock"
    )
    assert not second_signals.done.is_set(), "the second close must wait for the holder"
    assert not log.completed.is_set(), "the final frame must wait for the paused holder"
    pause.release.set()
    assert first_signals.done.wait(timeout=5.0), "the first daemon close must finish"
    assert second_signals.done.wait(timeout=5.0), "the second daemon close must finish"
    assert log.completed.wait(timeout=5.0), (
        "the final close must finish after the holder is released"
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


def test_bounded_delivery_close_finishes_after_its_grace() -> None:
    """A bounded close returns at the grace and later releases the lease."""
    log = _GatedLog()
    session = _open(_sink(typ.cast("typ.IO[str]", log)))
    log.block_on(f"::{session.stop_token}::\n")
    bracket = _SinkBracket(
        session=session,
        bounded_delivery=True,
        delivery_grace_s=0.05,
    )

    started = time.monotonic()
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
