"""Event buffering shared by the ``stamps_swapped`` fault and its control.

The stamp fault exchanges a stage's ``start`` and ``exit`` readings without
moving any event, so the exchange alone is what the checker must reject. That
needs the events buffered from the first ``start`` to the last ``exit``: holding
only the ``start`` would deliver intervening lines ahead of it and be rejected
for the reordering instead. The buffer is kept here so
:mod:`tests.helpers.event_parity.hook_faults` stays within the module-size
ceiling while both the fault and its no-swap control share one implementation.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum.events import ExecEvent
    from tests.helpers.event_parity.faults_support import FaultCounter

type _StampEmit = cabc.Callable[[_StageObservation, ExecEvent], None]


class _StampBuffer:
    """Release a stage's lifecycle events in arrival order, optionally swapping.

    Events are buffered from the first ``start`` until every started stage has
    exited, keeping all positions fixed while the endpoint readings exchange.
    ``swap=False`` is a timing-only control: same delay, no changed value.
    """

    def __init__(self, emit: _StampEmit, counter: FaultCounter, *, swap: bool) -> None:
        """Bind the original emitter, the fault counter, and the swap choice."""
        self._emit = emit
        self._counter = counter
        self._swap = swap
        self._buffered: list[tuple[_StageObservation, ExecEvent]] = []
        self._starts: dict[int, ExecEvent] = {}
        self._exits: dict[int, ExecEvent] = {}
        self._active = False

    def dispatch(self, observation: _StageObservation, event: ExecEvent) -> None:
        """Buffer events while any started stage is open, then flush."""
        phase = str(event.phase)
        key = id(observation)
        if not self._active and phase != "start":
            self._emit(observation, event)
            return
        self._active = True
        self._buffered.append((observation, event))
        match phase:
            case "start":
                self._starts.setdefault(key, event)
            case "exit":
                self._close(key, event)

    def _close(self, key: int, event: ExecEvent) -> None:
        """Record an exit, flushing once every started stage has exited."""
        if key not in self._starts or key in self._exits:
            return
        self._exits[key] = event
        self._counter.record()
        if self._starts.keys() == self._exits.keys():
            self._flush()

    def _flush(self) -> None:
        """Release the buffer in arrival order and reset its state."""
        for observation, event in self._buffered:
            self._emit(observation, self._rewrite(observation, event))
        self._buffered.clear()
        self._starts.clear()
        self._exits.clear()
        self._active = False

    def _rewrite(self, observation: _StageObservation, event: ExecEvent) -> ExecEvent:
        """Return the event with exchanged endpoint readings when asked."""
        if not self._swap:
            return event
        start = self._starts.get(id(observation))
        end = self._exits.get(id(observation))
        if start is None or end is None:
            return event
        if event is start:
            return dc.replace(event, timestamp=end.timestamp)
        if event is end:
            return dc.replace(event, timestamp=start.timestamp)
        return event


__all__ = ["_StampBuffer"]
