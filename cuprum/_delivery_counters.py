"""Provide pure saturating arithmetic for delivery-loss counters.

Queue and relay diagnostic owners use these reducers so counts stop at the
unsigned 64-bit maximum instead of wrapping.
"""

from __future__ import annotations

_DELIVERY_COUNTER_MAX = (1 << 64) - 1


def _saturating_add(current: int, increment: int) -> int:
    """Add non-negative accounting values without exceeding the fixed cap."""
    if current < 0 or increment < 0:
        msg = "delivery counter values must be non-negative"
        raise ValueError(msg)
    return min(current + increment, _DELIVERY_COUNTER_MAX)
