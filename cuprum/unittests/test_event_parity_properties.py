"""Generated workloads must keep the same payloads as the composed callback.

The matrix pins the payload for the finite combinations a caller chooses. This
module samples instead: arbitrary lines, chunk boundaries, hook sequences,
callback shapes, and metadata are drawn, driven through the real composed
callback via ``_consume_stream``, and compared against an oracle built from the
drawn inputs. The oracle never calls ``emit``, so the two cannot drift together.

The property extends the 5.2.2 dispatch specification (V1), whose event is
fixed, by adding the payload, modes, and generated inputs. A negative control
runs the same comparison with the ``env`` fault installed and requires it to
fail, so a passing run is not a comparison that cannot see a defect.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import io
import typing as typ

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cuprum._line_callbacks import (
    _compose_observation_line_callback,
    _StageStreamCallbacks,
)
from cuprum._observability import _wait_for_exec_hook_tasks
from cuprum._pipeline_types import _ExecutionHooks, _StageObservation
from cuprum._streams import _consume_stream
from cuprum.context.env_overlay import EnvMode
from cuprum.events import CaptureMode, ExecEvent
from cuprum.program import Program
from cuprum.unittests._stream_drain_support import (
    _LINE_BOUNDARY_CHARACTERS,
    _config,
    _reader,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="byte-mode replacement characters differ by platform encoding",
)

_SETTINGS = settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


class _PropProject:
    """A project stand-in carrying a drawn name."""

    def __init__(self, name: str) -> None:
        """Record the project name."""
        self.name = name


class _PropCmd:
    """A command stand-in exposing only what observation emission reads."""

    def __init__(self, program: str, argv: tuple[str, ...], project: str) -> None:
        """Bind the programme, argv, and project the stand-in reports."""
        self.program = Program(program)
        self._argv = argv
        self._project = _PropProject(project)

    @property
    def argv_with_program(self) -> tuple[str, ...]:
        """The full argv, programme first."""
        return (str(self.program), *self._argv)

    @property
    def project(self) -> _PropProject:
        """The project stand-in."""
        return self._project


@dc.dataclass(frozen=True, slots=True)
class _Case:
    """One generated workload case.

    Attributes
    ----------
    lines:
        The lines to write, each already terminated (or not) by the case.
    payload:
        The bytes the child writes, joined from ``lines``.
    split:
        Where to split ``payload`` into two chunks, exercising a split inside
        a line or inside a multi-byte character.
    program:
        The programme name.
    argv:
        The arguments after the programme.
    project:
        The project name.
    pid:
        The process identifier to bind, or ``None``.
    on_line:
        Whether a caller callback is registered.
    capture:
        Whether capture is on.
    echo:
        Whether echo is on.

    """

    lines: tuple[str, ...]
    split: int
    program: str
    argv: tuple[str, ...]
    project: str
    pid: int | None
    on_line: bool
    capture: bool
    echo: bool


# A single line's text, excluding the drain's own line-boundary characters so
# a generated line is one line rather than several. Line splitting is tested
# by its own properties in the drain tests.
_LINE_TEXT = st.text(
    alphabet=st.characters(
        # Exclude the drain's line boundaries and the surrogate range: a lone
        # surrogate is a valid Python ``str`` but cannot be UTF-8 encoded, and
        # a child writes bytes. Generators elsewhere in the suite exclude it
        # the same way.
        blacklist_characters="".join(_LINE_BOUNDARY_CHARACTERS),
        blacklist_categories=("Cs",),
    ),
    max_size=20,
)
_TERMINATOR = st.sampled_from(("\n", "\r\n"))


@st.composite
def _case(draw: st.DrawFn) -> _Case:
    """Draw one workload, its metadata, and the chunk split.

    Returns
    -------
    _Case
        A generated workload, ready to drive.
    """
    body = draw(st.lists(_LINE_TEXT, min_size=1, max_size=6))
    terminators = [draw(_TERMINATOR) for _ in body]
    if not draw(st.booleans()):
        # Leave the final line unterminated: it must still be emitted.
        terminators[-1] = ""
    lines = [text + end for text, end in zip(body, terminators, strict=True)]
    payload = "".join(lines).encode("utf-8")
    split = draw(st.integers(min_value=0, max_value=len(payload))) if payload else 0
    return _Case(
        lines=tuple(lines),
        split=split,
        program=draw(st.text(min_size=1, max_size=8).filter(str.isprintable)),
        argv=draw(st.lists(st.text(max_size=6), max_size=3).map(tuple)),
        project=draw(st.text(min_size=1, max_size=8).filter(str.isprintable)),
        pid=draw(st.one_of(st.none(), st.integers(min_value=0, max_value=2**31 - 1))),
        on_line=draw(st.booleans()),
        capture=draw(st.booleans()),
        echo=draw(st.booleans()),
    )


def _observation(case: _Case, captured: list[ExecEvent]) -> _StageObservation:
    """Build an observation carrying populated metadata and one hook."""
    return _StageObservation(
        cmd=typ.cast("typ.Any", _PropCmd(case.program, case.argv, case.project)),
        hooks=_ExecutionHooks(
            before_hooks=(), after_hooks=(), observe_hooks=(captured.append,)
        ),
        tags={"project": case.project},
        cwd=__import__("pathlib").Path("/prop/workdir"),
        env_overlay={"PARITY": "prop"},
        pending_tasks=[],
        wall_clock=lambda: 1_000_000_000.0,
        env_mode=EnvMode.REPLACE,
        resolved_path="/prop/bin",
        capture_mode=CaptureMode.BYTES,
    )


def _expected_fields(case: _Case, line: str) -> dict[str, object]:
    """Build the field dictionary a line event must equal, from the case.

    The oracle constructs the expected values from the drawn inputs and never
    calls ``emit``, so a drift between the two is a real divergence rather than
    a shared mistake.

    Returns
    -------
    dict[str, object]
        Each field name and the value the line event must carry.
    """
    return {
        "phase": "stdout",
        "program": case.program,
        "argv": (case.program, *case.argv),
        "cwd": __import__("pathlib").Path("/prop/workdir"),
        "env": {"PARITY": "prop"},
        "env_mode": EnvMode.REPLACE,
        "resolved_path": "/prop/bin",
        "capture_mode": CaptureMode.BYTES,
        "pid": case.pid,
        "line": line,
        "project": case.project,
    }


@_SETTINGS
@given(case=_case())
def test_generated_lines_reach_the_hook_with_the_drawn_payload(
    case: _Case,
) -> None:
    """Each emitted line event equals the oracle's fields for that line."""
    captured: list[ExecEvent] = []
    delivered: list[str] = []
    observation = _observation(case, captured)
    callback = _compose_observation_line_callback(
        observation,
        "stdout",
        _StageStreamCallbacks(
            pid=case.pid,
            on_line=(lambda event: delivered.append(event.text))
            if case.on_line
            else None,
            started_at=0.0,
        ),
    )
    assert callback is not None, "an observe hook must produce a callback"

    payload = "".join(case.lines).encode("utf-8")
    # An empty chunk reads as end of stream, so a two-chunk split must place the
    # boundary strictly inside the payload. ``split`` in ``(0, len)`` is used as
    # drawn; the boundary cases fall back to a single chunk.
    if 0 < case.split < len(payload):
        chunks = [payload[: case.split], payload[case.split :]]
    else:
        chunks = [payload]

    async def drive() -> None:
        """Drain the chunks through the callback and settle the hook tasks."""
        await _consume_stream(
            _reader(chunks),
            _config(io.StringIO(), echo=case.echo),
            on_line=callback,
        )
        await _wait_for_exec_hook_tasks(observation.pending_tasks)

    asyncio.run(drive())

    expected_lines = _decoded_lines(case.lines)
    if not payload:
        assert not captured, "an empty payload must emit no line events"
        return
    observed = [event.line for event in captured]
    assert observed == expected_lines, (
        f"lines diverged: expected {expected_lines!r}, got {observed!r}"
    )
    for event, line in zip(captured, expected_lines, strict=True):
        fields = _field_values(event)
        for name, expected in _expected_fields(case, line).items():
            assert fields[name] == expected, (
                f"line {line!r}: field {name!r} diverged; "
                f"expected {expected!r}, got {fields[name]!r}"
            )
    if case.on_line:
        assert delivered == expected_lines, (
            f"the callback must see each line: expected {expected_lines!r}, "
            f"got {delivered!r}"
        )
    else:
        assert not delivered, "no callback was set, so nothing may be delivered"


def _field_values(event: ExecEvent) -> dict[str, object]:
    """Return every declared field of an event by name.

    Returns
    -------
    dict[str, object]
        Each declared ``ExecEvent`` field and its value.
    """
    values = {field.name: getattr(event, field.name) for field in dc.fields(ExecEvent)}
    # ``program`` is bound to the command's program object, whose ``str`` form is
    # the catalogue identity; compare the identity, not the object.
    values["program"] = str(values["program"])
    return values


def _decoded_lines(lines: tuple[str, ...]) -> list[str]:
    """Return the lines the drain is expected to emit, terminators removed.

    Only a line that carried a terminator, or an unterminated line with text,
    is emitted. A trailing empty string with no terminator is not a line: the
    child wrote nothing after the last terminator, and the drain emits nothing
    for that.

    Returns
    -------
    list[str]
        The line texts the hook must receive, in write order.
    """
    decoded: list[str] = []
    for line in lines:
        if line.endswith("\r\n"):
            decoded.append(line[:-2])
        elif line.endswith("\n"):
            decoded.append(line[:-1])
        elif line:
            decoded.append(line)
    return decoded


_NEGATIVE = _Case(
    lines=("alpha\n", "beta\n"),
    split=2,
    program="prop-program",
    argv=(),
    project="prop-project",
    pid=1,
    on_line=False,
    capture=True,
    echo=False,
)


def test_the_env_fault_is_caught_by_the_same_comparison() -> None:
    """The comparison rejects a run with the ``env`` fault installed.

    This is the property's negative control: without it, a passing run would
    not show the comparison can see a defect in the fields it checks.
    """
    from tests.helpers.event_parity import faults

    captured: list[ExecEvent] = []
    observation = _observation(_NEGATIVE, captured)

    with faults.installed("env"):
        callback = _compose_observation_line_callback(
            observation,
            "stdout",
            _StageStreamCallbacks(pid=1, on_line=None, started_at=0.0),
        )
        assert callback is not None, (
            "an observe hook must produce a callback under the env fault"
        )
        asyncio.run(_drive(observation, callback, b"alpha\nbeta\n"))

    fields = [_field_values(event) for event in captured]
    assert fields, "the run must have emitted at least one line event"
    assert fields[0]["env"] is None, (
        "the env fault must clear env on the line event; "
        f"it carried {fields[0]['env']!r}"
    )
    expected_env = _expected_fields(_NEGATIVE, "alpha")["env"]
    assert fields[0]["env"] != expected_env, (
        "the comparison must see the env fault as a divergence"
    )


async def _drive(
    observation: _StageObservation,
    callback: cabc.Callable[[str], cabc.Awaitable[None] | None],
    payload: bytes,
) -> None:
    """Drain ``payload`` through ``callback`` and settle the hook tasks."""
    await _consume_stream(
        _reader((payload,)),
        _config(io.StringIO(), echo=False),
        on_line=callback,
    )
    await _wait_for_exec_hook_tasks(observation.pending_tasks)
