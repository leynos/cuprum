"""Original-worker ownership lasts until deferred annotation settlement."""

from __future__ import annotations

import asyncio
import functools
import io
import threading
import time

import pytest

from cuprum._bounded_delivery import _DeliveryResources, _DeliveryWorker
from cuprum._bounded_opening import _BoundedOpening, _prepare_presentation
from cuprum._delivery_admission import _WorkerPool
from cuprum._sink_lifecycle import _SinkBracket
from cuprum.sh import BoundedDelivery
from cuprum.sinks import GitHubActionsSink, SessionStart
from cuprum.sinks._github_actions_lease import _StopCommandLeases
from cuprum.sinks._github_actions_lease_log import _Failure, _Transition
from cuprum.unittests.test_sinks_github_actions_overlap import (
    _failure,
    _open,
    _sink,
    _success,
)


class _QueueObserver:
    """Expose the actual transition that transfers an annotation to the lease."""

    def __init__(self) -> None:
        """Create a fresh transition signal."""
        self.queued = threading.Event()

    def record(self, event: _Transition | _Failure) -> None:
        """Signal only a transition with retained annotations."""
        if isinstance(event, _Transition) and event.pending:
            self.queued.set()


@pytest.mark.parametrize("annotation_only", [False, True])
def test_owned_close_waits_outside_lease_lock(annotation_only: bool) -> None:
    """The final holder can publish while another close retains ownership."""
    log = io.StringIO()
    observer = _QueueObserver()
    leases = _StopCommandLeases(observer=observer)
    holder = _open(_sink(log, leases=leases))
    session = _open(_sink(log, emit_group=not annotation_only, leases=leases))
    pool = _WorkerPool(1)
    worker = _DeliveryWorker({}, 1, resources=_DeliveryResources(pool))
    worker.start()
    bracket = _SinkBracket(session, delivery=BoundedDelivery(128, 0.0))
    bracket.attach_worker(worker)
    try:
        worker.close(0)
        bracket.close_bounded(outcome=_failure())
        assert observer.queued.wait(2), "close must transfer its annotation"
        with pytest.raises(RuntimeError, match="capacity"):
            pool.start(lambda: None)
        holder.close(_success())
        worker.require_thread().join(2)
        assert not worker.require_thread().is_alive(), (
            "retirement must release the worker"
        )
        assert log.getvalue().count("::error ") == 1, "publish exactly one annotation"
    finally:
        holder.close(_success())
        worker.require_thread().join(2)


def test_failed_retirement_releases_annotation_owner() -> None:
    """A failed release clears queued blocks and wakes all surviving owners."""
    leases = _StopCommandLeases()
    log = io.StringIO()
    session = _open(_sink(log, leases=leases))
    holder = _open(_sink(log, leases=leases))
    session.close(_failure())
    settled = session._settled
    assert settled is not None, "a deferred annotation needs settlement ownership"
    assert not settled.is_set(), "the remaining holder owns publication"
    log.close()
    with pytest.raises(ValueError, match="closed file"):
        holder.close(_success())
    assert settled.is_set(), "failed retirement must release every waiting owner"
    assert leases._lookup(log) is None, "failed lease must retire permanently"


def _exercise_opening(opening: _BoundedOpening) -> threading.Thread:
    """Open and close through the admitted owner and report its identity."""
    bracket = _SinkBracket(None, delivery=BoundedDelivery(128, 2.0))
    bracket.opening = opening
    worker = _DeliveryWorker({}, 1, startup=opening.bind_destinations({}))
    bracket.attach_worker(worker)
    try:
        asyncio.run(
            _prepare_presentation(bracket, 2.0, time.monotonic(), time.monotonic)
        )
    finally:
        bracket.close(outcome=_success())
        if worker.has_worker:
            worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), "the session owner must retire"
    return worker.require_thread()


@pytest.mark.parametrize("explicit", [False, True])
def test_subclass_uses_destination_pinned_before_admission(*, explicit: bool) -> None:
    """An inherited sink uses the injected stderr or its original explicit log."""

    class InheritedSink(GitHubActionsSink):
        """Keep all adapter behaviour while changing its concrete type."""

    original, fallback, later = io.StringIO(), io.StringIO(), io.StringIO()
    sink = InheritedSink(original if explicit else None, force=True)
    opening = _BoundedOpening(sink, SessionStart("pinned", ()), stderr=fallback)
    sink.destination = later
    _exercise_opening(opening)
    expected, unused = (original, fallback) if explicit else (fallback, original)
    assert "::group::pinned" in expected.getvalue(), "pin the opening frame"
    assert "::endgroup::" in expected.getvalue(), "pin the terminal frame"
    assert not unused.getvalue(), "the inactive route must receive no output"
    assert not later.getvalue(), "mutation after setup cannot redirect the run"


@pytest.mark.parametrize("cached", [False, True])
def test_destination_descriptor_runs_only_on_owner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cached: bool,
) -> None:
    """A subclass property must resolve off-loop with the original stderr."""

    class DynamicSink(GitHubActionsSink):
        """Install a descriptor after the ordinary adapter initialization."""

    sink = DynamicSink(force=True)
    readers: list[threading.Thread] = []

    def read_destination(_sink: DynamicSink) -> None:
        """Decline an explicit destination while recording descriptor access."""
        readers.append(threading.current_thread())

    if cached:
        descriptor = functools.cached_property(read_destination)
        descriptor.__set_name__(DynamicSink, "destination")
        monkeypatch.setattr(DynamicSink, "destination", descriptor, raising=False)
        del sink.destination
    else:
        monkeypatch.setattr(
            DynamicSink, "destination", property(read_destination), raising=False
        )
    fallback = io.StringIO()
    opening = _BoundedOpening(sink, SessionStart("dynamic", ()), stderr=fallback)
    assert not readers, "setup must not enter the subclass descriptor"
    owner = _exercise_opening(opening)
    assert readers == [owner], "resolve the descriptor only on the worker"
    assert "::group::dynamic" in fallback.getvalue(), "use the pinned default stream"
