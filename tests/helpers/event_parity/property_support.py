"""The observation, stand-ins, and oracle values the parity property drives.

The property module keeps only its strategy call, its assertions, and its
negative control; everything here builds the synthesized ``_StageObservation``
a generated case describes, or reads a line event's fields into a comparable
dictionary. Nothing here asserts: assertions live in the test module (C7).
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ
from pathlib import Path

from cuprum._pipeline_types import _ExecutionHooks, _StageObservation
from cuprum.context.env_overlay import EnvMode
from cuprum.events import CaptureMode, ExecEvent
from cuprum.program import Program

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._line_callbacks import _LineHookOutcome
    from cuprum.events import ExecHook
    from cuprum.lines import LineEvent
    from tests.helpers.event_parity.property_inputs import _Case


class _Project:
    """A project stand-in carrying a drawn name."""

    def __init__(self, name: str) -> None:
        """Record the project name."""
        self.name = name


class _Cmd:
    """A command stand-in exposing only what observation emission reads."""

    def __init__(self, program: str, argv: tuple[str, ...], project: str) -> None:
        """Bind the programme, argv, and project the stand-in reports."""
        self.program = Program(program)
        self._argv = argv
        self._project = _Project(project)

    @property
    def argv_with_program(self) -> tuple[str, ...]:
        """The full argv, programme first."""
        return (str(self.program), *self._argv)

    @property
    def project(self) -> _Project:
        """The project stand-in."""
        return self._project


@dc.dataclass(slots=True)
class _Recorded:
    """One recorded event list per drawn hook, in drawn order.

    Each drawn hook has its own list rather than sharing one, so a hook that
    received a different event, or no event at all, is visible instead of being
    hidden by a sibling's correct record. That is the same separation the
    matrix runner makes when it gives every hook its own recorder.
    """

    per_hook: list[list[ExecEvent]] = dc.field(default_factory=list)


def _observation(case: _Case, recorded: _Recorded) -> _StageObservation:
    """Build an observation carrying the drawn metadata and drawn hooks."""
    return _StageObservation(
        cmd=typ.cast("typ.Any", _Cmd(case.program, case.argv, case.project)),
        hooks=_ExecutionHooks(
            before_hooks=(),
            after_hooks=(),
            observe_hooks=_drawn_hooks(case.hooks, recorded),
        ),
        tags={"project": case.project},
        cwd=Path(case.cwd),
        env_overlay=dict(case.env),
        pending_tasks=[],
        wall_clock=lambda: 1_000_000_000.0,
        monotonic_clock=lambda: 0.0,
        env_mode=EnvMode(case.env_mode),
        resolved_path=case.resolved_path,
        capture_mode=CaptureMode(case.capture_mode),
    )


def _drawn_hooks(
    kinds: cabc.Sequence[str],
    recorded: _Recorded,
) -> tuple[ExecHook, ...]:
    """Build one hook per drawn kind, each recording the events it received.

    The property draws one to four hook kinds from the three the suite runs:
    ``sync`` returns ``None``, ``async`` is an ``async def`` coroutine, and
    ``awaitable`` returns an object with ``__await__``. The kinds are the
    dispatcher's three branches, so running the drawn sequence proves that a
    sequence mixing them dispatches every shape and that each shape sees the
    same events.

    Returns
    -------
    tuple[ExecHook, ...]
        One hook per drawn kind, in drawn order.
    """
    recorded.per_hook.extend([] for _ in kinds)
    return tuple(
        _hook_for(kind, recorded.per_hook[index]) for index, kind in enumerate(kinds)
    )


def _hook_for(kind: str, captured: list[ExecEvent]) -> ExecHook:
    """Build one hook of the drawn kind, recording into ``captured``.

    Returns
    -------
    ExecHook
        The hook for the drawn kind.

    Raises
    ------
    ValueError
        If ``kind`` is not one of the three the suite draws.
    """
    match kind:
        case "sync":

            def sync_hook(event: ExecEvent) -> None:
                """Record the event synchronously."""
                captured.append(event)

            return sync_hook
        case "async":

            async def async_hook(event: ExecEvent) -> None:
                """Record the event from a native coroutine."""
                await asyncio.sleep(0)
                captured.append(event)

            return async_hook
        case "awaitable":

            def awaitable_hook(event: ExecEvent) -> cabc.Awaitable[None]:
                """Return a custom awaitable that records, as the suite's does."""
                return _RecordAwaitable(captured, event)

            return awaitable_hook
        case _:
            msg = f"unknown hook kind: {kind!r}"
            raise ValueError(msg)


class _RecordAwaitable:
    """A custom awaitable that is not a native coroutine.

    ``inspect.isawaitable`` accepts it because it defines ``__await__``, while
    ``types.CoroutineType`` rejects it because it is not a coroutine object, so
    the dispatcher takes its general awaitable branch. That is the branch the
    property must reach to exercise both the exact-type test and the general
    one.
    """

    __slots__ = ("_captured", "_event")

    def __init__(self, captured: list[ExecEvent], event: ExecEvent) -> None:
        """Bind the recording list and the event to record."""
        self._captured = captured
        self._event = event

    def __await__(self) -> cabc.Generator[object, None, None]:
        """Yield once, then record the event.

        Yields
        ------
        object
            Whatever the recording coroutine yields while parking.
        """
        yield from _record_after_yield(self._captured, self._event).__await__()


async def _record_after_yield(captured: list[ExecEvent], event: ExecEvent) -> None:
    """Yield one loop turn, then append ``event``."""
    await asyncio.sleep(0)
    captured.append(event)


def _field_values(line_event: ExecEvent) -> dict[str, object]:
    """Return every declared field of an event by name.

    Returns
    -------
    dict[str, object]
        Each declared ``ExecEvent`` field and its value, with the programme and
        the two closed-mode enums rendered as the spelling the case names.
    """
    values = {
        field.name: getattr(line_event, field.name) for field in dc.fields(ExecEvent)
    }
    values["program"] = str(values["program"])
    for name in ("env_mode", "capture_mode"):
        value = values[name]
        values[name] = getattr(value, "value", value)
    return values


def _on_line_for(
    case: _Case,
    delivered: list[str],
) -> cabc.Callable[[LineEvent], _LineHookOutcome] | None:
    """Return the caller callback the drawn shape asks for, or ``None``.

    Returns
    -------
    collections.abc.Callable[[LineEvent], _LineHookOutcome] | None
        The callback, or ``None`` for the ``absent`` shape.
    """
    if case.callback == "absent":
        return None

    def on_line(line_event: LineEvent) -> _LineHookOutcome:
        """Record a delivery, answering with an awaitable for that shape."""
        if case.callback != "awaitable":
            delivered.append(line_event.text)
            return None

        async def settle() -> None:
            """Yield once, as the ``lines()`` sink does under backpressure.

            The delivery is recorded *after* the suspension point, so a drain
            that never awaits this coroutine -- the defect the skipped-drain
            control exists for -- leaves the delivery unrecorded and the
            callback witness fires. Recording before the first ``await`` would
            make the witness blind to exactly that.
            """
            await asyncio.sleep(0)
            delivered.append(line_event.text)

        return settle()

    return on_line
