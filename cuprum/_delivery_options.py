"""Validate and normalize public presentation-delivery options.

RunOutputOptions and concurrent command configuration use these helpers to
select the finite default or preserve an explicit inline choice.
"""

from __future__ import annotations

import dataclasses as dc
import threading

from cuprum._byte_bound import _validate_positive_byte_bound


@dc.dataclass(frozen=True, slots=True)
class BoundedDelivery:
    """Select byte-bounded, off-loop delivery for echoed output.

    Parameters
    ----------
    max_queued_bytes : int
        Positive upper bound for payload bytes waiting in the run's shared
        stdout/stderr delivery queue. A chunk that does not fit is dropped
        from presentation and reported independently of capture. A chunk
        larger than this bound is dropped even when the queue is empty, so
        choose a bound at least as large as the largest chunk to deliver.
        The same number limits data items. Each dynamic text decoder also
        reserves one zero-byte EOF record. Text costs four bytes per
        character against a separate retained-payload limit. Worker capacity
        is shared across runs. Exhaustion raises ``RuntimeError`` for required
        opening and drops optional presentation.
    drain_grace_s : float | None, default=None
        One allowance for drain and close. A custom policy omitting this
        value uses 250 ms. Values cannot exceed ``threading.TIMEOUT_MAX``.
        A blocked call may finish later on the original daemon worker.

    Examples
    --------
    >>> delivery = BoundedDelivery(max_queued_bytes=256 * 1024)
    >>> delivery.max_queued_bytes
    262144
    """

    max_queued_bytes: int
    drain_grace_s: float | None = None


# Four full reads. See ADR-0040 for the queue and settlement sweep.
_DEFAULT_DELIVERY = BoundedDelivery(max_queued_bytes=256 * 1024, drain_grace_s=0.05)


def _default_delivery() -> BoundedDelivery:
    """Resolve omission independently of explicit inline delivery."""
    return _DEFAULT_DELIVERY


def _validate_delivery_options(
    delivery: object,
) -> BoundedDelivery | None:
    """Validate and normalize a bounded-delivery option object."""
    if delivery is None:
        return None
    if not isinstance(delivery, BoundedDelivery):
        msg = "RunOutputOptions delivery must be a BoundedDelivery or None"
        raise TypeError(msg)
    _validate_queue_capacity(delivery.max_queued_bytes)
    drain_grace_s = _normalize_drain_grace(delivery.drain_grace_s)
    if drain_grace_s is None:
        return delivery
    return BoundedDelivery(delivery.max_queued_bytes, drain_grace_s)


def _validate_queue_capacity(max_queued_bytes: object) -> None:
    """Require a strictly positive integer queue capacity."""
    _validate_positive_byte_bound(
        max_queued_bytes,
        field="BoundedDelivery max_queued_bytes",
    )


def _normalize_drain_grace(drain_grace_s: object) -> float | None:
    """Validate an optional finite drain grace and normalize it to float."""
    if drain_grace_s is None:
        return None
    if isinstance(drain_grace_s, bool):
        msg = "BoundedDelivery drain_grace_s must be a finite number or None"
        raise TypeError(msg)
    return _finite_drain_grace(drain_grace_s)


def _finite_drain_grace(value: object) -> float:
    """Convert a numeric grace and reject values that cannot bound a wait."""
    if not isinstance(value, int | float):
        msg = "BoundedDelivery drain_grace_s must be a finite number or None"
        raise TypeError(msg)
    try:
        grace = float(value)
    except OverflowError as exc:
        msg = "BoundedDelivery drain_grace_s must be finite"
        raise ValueError(msg) from exc
    if not 0 <= grace <= threading.TIMEOUT_MAX:
        msg = (
            "BoundedDelivery drain_grace_s must be between 0 and threading.TIMEOUT_MAX"
        )
        raise ValueError(msg)
    return grace
