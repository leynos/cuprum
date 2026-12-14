"""The recorders, hooks, and injected clocks a cell run installs.

Every hook has its own recorder, so two hooks never share state. The awaitable
hook parks until every ``exit`` event has been delivered and then yields 200
loop turns: a hook that merely yields once finishes inside the same loop turn
that stops the run, so it cannot detect a skipped final drain. The wall clock
and monotonic clock are separate injectable clocks, distinguished by base, so a
line stamped from the wrong one is detectable.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum.events import ExecEvent
from tests.helpers.event_parity import matrix

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecHook
    from cuprum.lines import LineEvent
    from tests.helpers.event_parity.runner_types import _Journal


class _StepClock:
    """A clock that increases by one on every read.

    Distinct readings are what make a reused reading detectable, so
    ``readings`` records every one. A *base offset* separates the wall clock
    from the monotonic clock: the wall clock starts in epoch seconds (around
    1e9) and the monotonic clock starts near zero, so a line stamped from the
    monotonic clock is distinguishable from one stamped from the wall clock.
    That is what lets a fault that swaps the two be rejected.
    """

    def __init__(self, base: float = 1_000_000_000.0) -> None:
        """Start the clock at ``base``."""
        self._base = base
        self._step = 0
        self.readings: list[float] = []

    def __call__(self) -> float:
        """Return the next reading, recording it."""
        self._step += 1
        reading = self._base + self._step
        self.readings.append(reading)
        return reading


class _Parked:
    """A slot the awaitable hook reserved at call time and has not yet filled."""

    __slots__ = ()

    def __repr__(self) -> str:
        """Render as a stable marker."""
        return "<parked>"


_PARKED = _Parked()


@dc.dataclass(slots=True)
class _Recorder:
    """One hook's retained events, in call order.

    ``slots`` is reserved when a hook is *called*, not when its awaitable
    finishes. A synchronous hook fills its slot immediately. The awaitable hook
    fills it only after the park, so a run that never waits for its hooks leaves
    placeholders behind and its line records are absent — which is exactly what
    makes a skipped final drain visible. Reserving at call time also keeps the
    recorded order the call order, so the awaitable hook's records are not
    reordered by the scheduling of its resumptions.
    """

    slots: list[ExecEvent | _Parked] = dc.field(default_factory=list)

    def reserve(self) -> int:
        """Reserve the next slot and return its index."""
        self.slots.append(_PARKED)
        return len(self.slots) - 1

    def fill(self, index: int, event: ExecEvent) -> None:
        """Fill an already-reserved slot."""
        self.slots[index] = event

    def events(self) -> tuple[ExecEvent, ...]:
        """Return the events that were actually recorded, in call order."""
        return tuple(slot for slot in self.slots if isinstance(slot, ExecEvent))


class _AwaitableEventHook:
    """A plain callable returning an awaitable, parking until every exit.

    ``__call__`` is deliberately not ``async def``: this is the shape that
    reaches ``inspect.isawaitable`` rather than the native-coroutine branch.
    Every event is retained only after the park, so a run that does not wait
    for its hooks loses the records this suite is built to see.
    """

    def __init__(
        self,
        recorder: _Recorder,
        all_exited: asyncio.Event,
        exit_count: int,
    ) -> None:
        """Bind the recorder, the exit latch, and the number of exits expected."""
        self._recorder = recorder
        self._all_exited = all_exited
        self._exits_expected = exit_count
        self._exits_seen = 0

    def __call__(self, event: ExecEvent) -> cabc.Awaitable[None]:
        """Reserve this event's slot, then park until every exit is delivered.

        The slot is reserved now, at call time, so the recorded order is the
        call order. It is filled only after the park, with 200 loop turns of
        grace, so a run that does not wait for its hooks leaves it empty.

        Returns
        -------
        collections.abc.Awaitable[None]
            The coroutine that parks and then fills the reserved slot.
        """
        index = self._recorder.reserve()
        if event.phase == "exit":
            self._exits_seen += 1
            if self._exits_seen >= self._exits_expected:
                self._all_exited.set()
        return self._settle(index, event)

    async def _settle(self, index: int, event: ExecEvent) -> None:
        """Park until every exit is in, yield 200 turns, then fill the slot."""
        async with asyncio.timeout(10.0):
            await self._all_exited.wait()
        for _ in range(200):
            await asyncio.sleep(0)
        self._recorder.fill(index, event)


@dc.dataclass(slots=True)
class _HookSet:
    """The recorders, latch, and journal one cell's hooks share."""

    recorders: dict[str, _Recorder]
    journal: _Journal
    all_exited: asyncio.Event
    exit_count: int

    def sync_hook(self, event: ExecEvent) -> None:
        """Retain the event and record a line's synchronous delivery."""
        self.recorders["sync"].slots.append(event)
        self.journal.record_hook(event)

    def async_hook(self, event: ExecEvent) -> cabc.Awaitable[None]:
        """Retain the event from a native coroutine."""
        recorder = self.recorders["async"]
        index = recorder.reserve()

        async def retain() -> None:
            """Fill the reserved slot from a native coroutine.

            A genuine coroutine, not a completed object: ``async def`` is the
            shape whose native coroutine reaches the dispatcher's exact
            ``CoroutineType`` branch.
            """
            await asyncio.sleep(0)
            recorder.fill(index, event)

        return retain()

    def awaitable_hook(self) -> _AwaitableEventHook:
        """Return the parking awaitable hook for this cell."""
        return _AwaitableEventHook(
            self.recorders["awaitable"], self.all_exited, self.exit_count
        )


def _observe_hooks(hooks: _HookSet, kind: matrix.HookKind) -> tuple[ExecHook, ...]:
    """Build the hooks one cell registers, each with its own recorder."""
    awaitable = hooks.awaitable_hook()
    match kind:
        case matrix.HookKind.SYNC:
            return (hooks.sync_hook,)
        case matrix.HookKind.ASYNC:
            return (hooks.async_hook,)
        case matrix.HookKind.AWAITABLE:
            return (awaitable,)
        case matrix.HookKind.MIXED:
            return (hooks.sync_hook, awaitable)
        case _:
            msg = f"unknown hook kind: {kind!r}"
            raise ValueError(msg)


def _line_callback(
    cell: matrix.Cell,
    journal: _Journal,
) -> cabc.Callable[[LineEvent], None] | None:
    """Return the caller's ``on_line`` when the mode asks for one."""
    if not cell.mode.line_callback:
        return None

    def record(event: LineEvent) -> None:
        """Retain the delivered line and its position in the journal."""
        journal.record_callback(event)

    return record


__all__ = [
    "_HookSet",
    "_Recorder",
    "_StepClock",
    "_line_callback",
    "_observe_hooks",
]
