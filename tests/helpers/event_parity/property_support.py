"""The observation, stand-ins, and oracle values the parity property drives.

The property module keeps only its strategy call, its assertions, and its
negative control; everything here builds the synthesized ``_StageObservation``
a generated case describes, or reads a line event's fields into a comparable
dictionary. Nothing here asserts: assertions live in the test module (C7).
"""

from __future__ import annotations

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


def _observation(case: _Case, captured: list[ExecEvent]) -> _StageObservation:
    """Build an observation carrying the drawn metadata and one hook."""
    return _StageObservation(
        cmd=typ.cast("typ.Any", _Cmd(case.program, case.argv, case.project)),
        hooks=_ExecutionHooks(
            before_hooks=(), after_hooks=(), observe_hooks=(captured.append,)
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
        delivered.append(line_event.text)
        if case.callback != "awaitable":
            return None

        async def settle() -> None:
            """Yield once, as the ``lines()`` sink does under backpressure."""

        return settle()

    return on_line
