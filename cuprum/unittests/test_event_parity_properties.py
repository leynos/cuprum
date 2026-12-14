"""Generated workloads must keep the same payloads as the composed callback.

The matrix pins the payload for the finite combinations a caller chooses. This
module samples instead: arbitrary lines, chunk boundaries, hook sequences,
callback shapes, and metadata are drawn, driven through the real composed
callback via ``_consume_stream``, and compared against an oracle built from the
drawn inputs. The oracle never calls ``emit``, so the two cannot drift together.

The property extends the 5.2.2 dispatch specification (V1), whose event is
fixed, by adding the payload, modes, and generated inputs. ``hypothesis.event``
labels each example's class, and a ``hypothesis.find`` check shows every class
is reachable, so a label cannot be silently empty. A negative control runs the
same comparison with the ``env`` fault installed and requires it to fail.

The drawn ``capture`` value decides what the drain must report: the decoded
payload when capture is on, and ``None`` when it is off.
"""

from __future__ import annotations

import asyncio
import io
import typing as typ

import pytest
from hypothesis import HealthCheck, event, find, given, settings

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
from tests.helpers.event_parity.property_inputs import _Case
from tests.helpers.event_parity.property_support import (
    _field_values,
    _observation,
    _on_line_for,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum.events import ExecEvent

pytestmark = pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="byte-mode replacement characters differ by platform encoding",
)

_SETTINGS = settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@_SETTINGS
@given(case=property_inputs._case())
def test_generated_lines_reach_the_hook_with_the_drawn_payload(case: _Case) -> None:
    """Each line event equals the oracle, and the drawn capture is honoured."""
    for label in property_inputs.classify(case):
        event(label)
    captured: list[ExecEvent] = []
    delivered: list[str] = []
    observation = _observation(case, captured)
    callback = _compose_observation_line_callback(
        observation,
        "stdout",
        _StageStreamCallbacks(
            pid=case.pid,
            on_line=_on_line_for(case, delivered),
            started_at=0.0,
        ),
    )
    assert callback is not None, "an observe hook must produce a callback"
    drain = asyncio.run(_drive(observation, callback, case))

    expected_lines = property_inputs.decoded_lines(case)
    _assert_capture(case, drain.payload)
    _assert_events(case, captured, expected_lines)
    _assert_deliveries(case, delivered, expected_lines)


def _assert_capture(case: _Case, payload: str | bytes | None) -> None:
    """Assert the drain's payload matches the drawn capture mode."""
    if not case.capture:
        assert payload is None, (
            f"capture was off, so the drain must report no payload: {payload!r}"
        )
        return
    captured_text = "".join(case.lines)
    assert payload == captured_text, (
        f"captured text diverged: expected {captured_text!r}, got {payload!r}"
    )


def _assert_events(
    case: _Case,
    captured: cabc.Sequence[ExecEvent],
    expected_lines: tuple[str, ...],
) -> None:
    """Assert every hook event carries the drawn line and oracle fields."""
    observed = [line_event.line for line_event in captured]
    assert observed == list(expected_lines), (
        f"lines diverged: expected {expected_lines!r}, got {observed!r}"
    )
    for line_event, line in zip(captured, expected_lines, strict=True):
        fields = _field_values(line_event)
        for name, expected in property_inputs.expected_fields(case, line).items():
            assert fields[name] == expected, (
                f"line {line!r}: field {name!r} diverged; "
                f"expected {expected!r}, got {fields[name]!r}"
            )


def _assert_deliveries(
    case: _Case,
    delivered: cabc.Sequence[str],
    expected_lines: tuple[str, ...],
) -> None:
    """Assert the caller's callback saw each line, by its drawn shape."""
    if case.callback == "absent":
        assert not delivered, "no callback was set, so nothing may be delivered"
        return
    assert list(delivered) == list(expected_lines), (
        f"the callback must see each line: expected {expected_lines!r}, "
        f"got {list(delivered)!r}"
    )


async def _drive(
    observation: _StageObservation,
    callback: cabc.Callable[[str], cabc.Awaitable[None] | None],
    case: _Case,
) -> _CapturedDrain:
    """Drain the case's chunks and settle its hook tasks.

    Returns
    -------
    _CapturedDrain
        The drain result, holding the payload the drawn mode asks for.
    """
    policy = _FULL_CAPTURE if case.capture else None
    drain = await _consume_stream(
        _reader(property_inputs.chunks(case)),
        _config(io.StringIO(), echo=case.echo, capture=policy),
        on_line=callback,
    )
    await _wait_for_exec_hook_tasks(observation.pending_tasks)
    return drain


def test_each_class_the_property_labels_is_reachable() -> None:
    """Every class the property labels can be drawn, so no label is empty.

    ``hypothesis.find`` searches for one witness of each shape rather than
    trusting that an unlabelled run happened to cover it.
    """
    labels = (
        "empty-line",
        "no-trailing-newline",
        "split-inside-line",
        "split-multibyte",
        "callback-awaitable",
    )
    for label in labels:
        found = find(
            property_inputs._case(),
            lambda case, label=label: label in property_inputs.classify(case),
            settings=settings(max_examples=300, deadline=None),
        )
        assert found is not None, f"the {label!r} class was not reachable"


_NEGATIVE = _Case(
    lines=("alpha\n", "beta\n"),
    split=2,
    hooks=("sync",),
    callback="absent",
    capture=True,
    echo=False,
    cwd="/prop/workdir",
    env=(("PARITY", "prop"),),
    env_mode="replace",
    resolved_path=None,
    capture_mode="text",
    pid=1,
    program="prop-program",
    argv=(),
    project="prop-project",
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
        # Composed inside the block: the fault replaces the factory that binds
        # the emitter, and a callback composed before it would hold the real one.
        callback = _compose_observation_line_callback(
            observation,
            "stdout",
            _StageStreamCallbacks(pid=1, on_line=None, started_at=0.0),
        )
        assert callback is not None, (
            "an observe hook must produce a callback under the env fault"
        )
        asyncio.run(_drive_payload(observation, callback, b"alpha\nbeta\n"))

    fields = [_field_values(line_event) for line_event in captured]
    assert fields, "the run must have emitted at least one line event"
    assert fields[0]["env"] is None, (
        "the env fault must clear env on the line event; "
        f"it carried {fields[0]['env']!r}"
    )
    expected_env = property_inputs.expected_fields(_NEGATIVE, "alpha")["env"]
    assert fields[0]["env"] != expected_env, (
        "the comparison must see the env fault as a divergence"
    )


async def _drive_payload(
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
