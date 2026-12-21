"""Original-worker ownership lasts until deferred annotation settlement."""

from __future__ import annotations

import io
import threading

import pytest

from cuprum._bounded_delivery import _DeliveryResources, _DeliveryWorker
from cuprum._delivery_admission import _WorkerPool
from cuprum._sink_lifecycle import _SinkBracket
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
    bracket = _SinkBracket(session, bounded_delivery=True, delivery_grace_s=0.0)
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
