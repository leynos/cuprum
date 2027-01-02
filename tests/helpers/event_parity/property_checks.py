"""The oracle comparison the generated property and its control both use.

The property module keeps its strategy call, its assertions, and its negative
control within the repository's shorter ceiling by holding the comparison here.
``divergences`` judges one run's captured payload, every drawn hook's recorded
events, and the caller callback's deliveries against the case's drawn inputs, so
the property and its control exercise exactly one comparison rather than two
that could drift apart.

Every check returns its findings rather than raising: assertions live in the
test module (C7), and a control that asserted separately could pass while the
property's own comparison had stopped looking at a field. ``run_negative``
drives one case through the real composed callback under an optional fault, so
the control's run is built by the same code the property uses.
"""

from __future__ import annotations

import asyncio
import io
import typing as typ

from cuprum._line_callbacks import (
    _compose_observation_line_callback,
    _StageStreamCallbacks,
)
from cuprum._observability import _wait_for_exec_hook_tasks
from cuprum._streams import _consume_stream
from cuprum.unittests._stream_drain_support import (
    _FULL_CAPTURE,
    _config,
    _reader,
)
from tests.helpers.event_parity import property_inputs
from tests.helpers.event_parity.property_support import (
    _field_values,
    _observation,
    _on_line_for,
    _Recorded,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum.events import ExecEvent
    from tests.helpers.event_parity.property_inputs import _Case


class RunResult(typ.NamedTuple):
    """Everything one run produced, for the shared comparison.

    Attributes
    ----------
    recorded:
        One recorded event list per drawn hook.
    payload:
        The drain's captured payload, or ``None`` when capture was off.
    delivered:
        The caller callback's deliveries, in order.

    """

    recorded: _Recorded
    payload: str | bytes | None
    delivered: list[str]


def divergences(case: _Case, run: RunResult) -> list[str]:
    """Return every divergence one run shows against the drawn case.

    One function judges the property and its negative control, so the control
    exercises exactly the comparison the property relies on rather than a
    separate check that could drift from it.

    Parameters
    ----------
    case:
        The drawn case the run must match.
    run:
        The recorded hooks, the captured payload, and the deliveries.

    Returns
    -------
    list[str]
        One message per divergence, empty when the run matches the oracle.
    """
    expected_lines = property_inputs.decoded_lines(case)
    problems: list[str] = []
    problems.extend(_capture_problems(case, run.payload))
    problems.extend(_hook_problems(case, run.recorded, expected_lines))
    problems.extend(_delivery_problems(case, run.delivered, expected_lines))
    return problems


def _capture_problems(case: _Case, payload: str | bytes | None) -> list[str]:
    """Return what is wrong with the drain's captured payload.

    Returns
    -------
    list[str]
        One message when the capture disagrees with the drawn mode.
    """
    if not case.capture:
        if payload is None:
            return []
        return [f"capture was off, so the drain must report no payload: {payload!r}"]
    captured_text = "".join(case.lines)
    if payload == captured_text:
        return []
    return [f"captured text diverged: expected {captured_text!r}, got {payload!r}"]


def _hook_problems(
    case: _Case,
    recorded: _Recorded,
    expected_lines: tuple[str, ...],
) -> list[str]:
    """Return what is wrong with each drawn hook's recorded events.

    Every drawn hook is compared, not only the first, so a kind that received
    the wrong events is named rather than hidden behind a sibling's correct
    record.

    Returns
    -------
    list[str]
        One message per line or field that diverged in any hook.
    """
    problems: list[str] = []
    for index, events in enumerate(recorded.per_hook):
        problems.extend(_one_hook_problems(case, index, events, expected_lines))
    return problems


def _one_hook_problems(
    case: _Case,
    index: int,
    events: cabc.Sequence[ExecEvent],
    expected_lines: tuple[str, ...],
) -> list[str]:
    """Return what is wrong with one drawn hook's recorded events.

    The line sequence is checked before the fields, because a field cannot be
    attributed to a line when the sequences already disagree.

    Returns
    -------
    list[str]
        One message for diverging lines, or one per diverging field.
    """
    label = f"hook {index} ({case.hooks[index]})"
    observed = [line_event.line for line_event in events]
    if observed != list(expected_lines):
        return [
            (f"{label} lines diverged: expected {expected_lines!r}, got {observed!r}")
        ]
    problems: list[str] = []
    for line_event, line in zip(events, expected_lines, strict=True):
        problems.extend(_field_problems(case, label, line_event, line))
    return problems


def _field_problems(
    case: _Case,
    label: str,
    line_event: ExecEvent,
    line: str,
) -> list[str]:
    """Return one message per field of one line event that diverged.

    Returns
    -------
    list[str]
        One message per diverging field.
    """
    fields = _field_values(line_event)
    return [
        (
            f"{label} line {line!r}: field {name!r} diverged; "
            f"expected {expected!r}, got {fields[name]!r}"
        )
        for name, expected in property_inputs.expected_fields(case, line).items()
        if fields[name] != expected
    ]


def _delivery_problems(
    case: _Case,
    delivered: cabc.Sequence[str],
    expected_lines: tuple[str, ...],
) -> list[str]:
    """Return what is wrong with the caller callback's deliveries.

    Returns
    -------
    list[str]
        One message when the deliveries disagree with the drawn callback shape.
    """
    if case.callback == "absent":
        if not delivered:
            return []
        return [f"no callback was set, so nothing may be delivered: {delivered!r}"]
    if list(delivered) == list(expected_lines):
        return []
    return [
        (
            f"the callback must see each line: expected {expected_lines!r}, "
            f"got {list(delivered)!r}"
        )
    ]


def run_case(case: _Case, fault: str | None = None) -> RunResult:
    """Run ``case`` through the real composed callback, optionally under a fault.

    Parameters
    ----------
    case:
        The case to drive.
    fault:
        A fault to install around the composition, or ``None`` for a clean run.

    Returns
    -------
    RunResult
        The recorded hooks, the captured payload, and the deliveries.

    Raises
    ------
    AssertionError
        If the observation produced no callback, which a case with an observe
        hook never should.
    """
    from tests.helpers.event_parity import faults

    recorded = _Recorded()
    delivered: list[str] = []
    observation = _observation(case, recorded)
    with faults.installed(fault):
        # Composed inside the block: a fault replaces the factory that binds the
        # emitter, and a callback composed before it would hold the real one.
        callback = _compose_observation_line_callback(
            observation,
            "stdout",
            _StageStreamCallbacks(
                pid=case.pid,
                on_line=_on_line_for(case, delivered),
                started_at=0.0,
                cancelled=lambda: False,
            ),
        )
        if callback is None:
            msg = "an observe hook must produce a callback"
            raise AssertionError(msg)
        payload = asyncio.run(_drain(observation, callback, case))
    return RunResult(recorded=recorded, payload=payload, delivered=delivered)


async def _drain(
    observation: _StageObservation,
    callback: cabc.Callable[[str], cabc.Awaitable[None] | None],
    case: _Case,
) -> str | bytes | None:
    """Drain the case's chunks through ``callback`` and settle its hooks.

    The drawn capture, echo, and chunk split decide what the drain reports, so
    the run is fed exactly the input window its oracle was built from rather
    than the whole payload in one chunk.

    Returns
    -------
    str | bytes | None
        The drain's captured payload.
    """
    policy = _FULL_CAPTURE if case.capture else None
    drain = await _consume_stream(
        _reader(property_inputs.chunks(case)),
        _config(io.StringIO(), echo=case.echo, capture=policy),
        on_line=callback,
    )
    await _wait_for_exec_hook_tasks(observation.pending_tasks)
    return drain.payload


__all__ = ["RunResult", "divergences", "run_case"]
