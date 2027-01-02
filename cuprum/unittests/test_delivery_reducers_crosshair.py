"""Check production presentation decisions over exact integer clocks and charges."""

from __future__ import annotations

import importlib
import typing as typ

import pytest

from cuprum._delivery_admission import (
    _MARKER_CHARS,
    _reserve_payload,
    _retire_workers,
    _transfer_payload,
)
from cuprum._delivery_counters import _DELIVERY_COUNTER_MAX, _saturating_add
from cuprum._delivery_settlement import _settlement_window
from cuprum.unittests._crosshair_support import (
    _crosshair_unavailable_symbols,
    _warn_crosshair_unavailable,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PROBE_FAILURES: tuple[type[BaseException], ...] = (BaseException,)

try:
    importlib.import_module("crosshair.core_and_libs")
    from crosshair.options import AnalysisKind, AnalysisOptionSet
    from crosshair.statespace import MessageType
    from crosshair.test_util import check_states
except _PROBE_FAILURES as _error:
    _reason, AnalysisOptionSet, AnalysisKind, MessageType, check_states = (
        _crosshair_unavailable_symbols(_error)
    )
    _warn_crosshair_unavailable(_reason)
else:
    _reason = "CrossHair available"


def _reservation(source: int, retained: int, items: int) -> bool:
    """Check joint reservation in a two-byte queue.

    pre: 0 <= source <= 2
    pre: 0 <= retained <= 2
    pre: 0 <= items <= 2
    post: __return__

    Returns
    -------
    bool
        Whether the admission decision and balances agree.
    """
    ceiling = 4 * (2 + _MARKER_CHARS)
    queued = (source, ceiling - retained)
    result = _reserve_payload(2, queued, (1, 1), items)
    if max(source, items) == 2 or retained == 0:
        return result is None and queued == (source, ceiling - retained)
    return result == (source + 1, ceiling - retained + 1)


def _transfer(source: int, retained: int) -> bool:
    """Check transfer of both charges into flight.

    pre: 0 <= source <= 2
    pre: 1 <= retained <= 4
    post: __return__

    Returns
    -------
    bool
        Whether transfer restores both initial balances.
    """
    queued = (1, 4)
    active = (source, retained)
    total = _reserve_payload(3, queued, active, 1)
    return total is not None and _transfer_payload(total, active) == queued


def _retirement(first: bool, second: bool) -> bool:
    """Only confirmed exits release credit, even when observed twice.

    post: __return__

    Returns
    -------
    bool
        Whether each exit releases exactly one charge.
    """
    exited: set[int] = set()
    if first:
        exited.add(1)
    if second:
        exited.add(2)
    alive, returned = _retire_workers({1, 2}, exited)
    repeated, more = _retire_workers(alive, exited)
    return (
        (1 in alive) != first
        and (2 in alive) != second
        and len(alive) + returned == 2
        and repeated == alive
        and more == 0
    )


def _deadline(start: int, elapsed: int, delay: int) -> bool:
    """Two later waits consume elapsed time without changing expiry.

    pre: 0 <= start <= 1
    pre: 0 <= elapsed <= 3
    pre: 0 <= delay <= 2
    post: __return__

    Returns
    -------
    bool
        Whether both phases consume a single deadline.
    """
    end, initial = _settlement_window(None, start, 2)
    next_end, drain = _settlement_window(end, start + elapsed, 2)
    final_end, close = _settlement_window(next_end, start + elapsed + delay, 2)
    return (
        end == next_end == final_end == start + 2
        and 0 <= close <= drain <= initial == 2
        and close == max(0, 2 - elapsed - delay)
    )


def _diagnostic(headroom: int, increment: int) -> bool:
    """Check saturation at the unsigned ceiling.

    pre: 0 <= headroom <= 2
    pre: 0 <= increment <= 3
    post: __return__

    Returns
    -------
    bool
        Whether the count saturates without wrapping.
    """
    current = _DELIVERY_COUNTER_MAX - headroom
    updated = _saturating_add(current, increment)
    return updated - current == min(headroom, increment)


@pytest.mark.crosshair
@pytest.mark.timeout(360)
@pytest.mark.parametrize(
    "contract", [_reservation, _transfer, _retirement, _deadline, _diagnostic]
)
@pytest.mark.skipif(check_states is None, reason=_reason)
def test_delivery_contract(contract: cabc.Callable[..., bool]) -> None:
    """Require confirmation for every supported analysis, including every branch."""
    if check_states is None:
        pytest.skip(_reason)
    check_states(
        contract,
        MessageType.CONFIRMED,
        AnalysisOptionSet(
            analysis_kind=(AnalysisKind.PEP316,), per_condition_timeout=60
        ),
    )
