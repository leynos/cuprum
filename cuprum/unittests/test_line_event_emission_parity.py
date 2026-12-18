"""Payload parity between the line callback and generic emission.

Roadmap item 5.2.1 hoists invariant execution metadata out of the per-line
callback so a line no longer rebuilds it. These tests pin the payload the line
callback produces against the generic :meth:`_StageObservation.emit` oracle.

They pass before *and* after the hoist: payload characterization alone is the
contract the hoist must not break, not the red test. The red assertions live in
the preparation-cost module beside this one.

The comparison reads ``dataclasses.fields`` values directly rather than
``dataclasses.asdict``: the latter recurses into read-only mappings and can
fail on values it cannot copy.
"""

from __future__ import annotations

import dataclasses as dc
import pathlib
import typing as typ
import uuid

import pytest

from cuprum._line_callbacks import _compose_line_callbacks, _LineEmissionContext
from cuprum._line_event_emitter import _LineEventEmitter
from cuprum._pipeline_types import _EventDetails
from cuprum.echo_events import EchoStream
from cuprum.events import ExecEvent, ExecId
from cuprum.unittests.test_line_event_emission_support import (
    _fields,
    _make_bare_observation,
    _make_observation,
)
from cuprum.unittests.test_line_event_emission_support_props import (
    _assert_oracle_parity,
)
from tests.helpers.event_parity import faults

if typ.TYPE_CHECKING:
    from cuprum.lines import LineStreamName

# The field names the emitter binds and the event carries, derived rather than
# listed: a field added to both is covered the moment it is declared, which is
# the point — the likeliest real regression is a new invariant field the
# emitter forgets to copy, and a hand-maintained list would not see it.
_EMITTER_FIELDS = frozenset(field.name for field in dc.fields(_LineEventEmitter))
_EVENT_FIELDS = frozenset(field.name for field in dc.fields(ExecEvent))
_SHARED_FIELDS = _EMITTER_FIELDS & _EVENT_FIELDS

# The fields a line event legitimately varies in against another event. They
# are excluded from the hoisted-field guard, and must stay excluded.
_LINE_SPECIFIC_FIELDS = frozenset({"phase", "line", "timestamp"})

# The five metadata fields a hand-built observation leaves absent. The rest of
# ``_HOISTED_METADATA`` is bound by the command, the observation factory, or the
# emission call itself, so absence is asserted over exactly these five — the
# set roadmap item 5.2.1 hoists and this plan is about.
_ABSENT_WHEN_UNBOUND = frozenset({
    "cwd",
    "env",
    "env_mode",
    "resolved_path",
    "capture_mode",
})

# The hoisted metadata fields this plan is about. They are shared by
# construction, but naming them keeps a refactor from quietly shrinking the
# guard's reach to a subset.
_HOISTED_METADATA = frozenset({
    "program",
    "argv",
    "cwd",
    "env",
    "env_mode",
    "resolved_path",
    "capture_mode",
    "pid",
    "tags",
    "project",
    "exec_id",
})


def _emit_one_line(observation: object) -> ExecEvent:
    """Drive one line through the composed callback and return the event."""
    callback = _compose_line_callbacks(
        observation,  # ty: ignore[invalid-argument-type]
        _LineEmissionContext(stream="stdout", pid=4242, on_line=None, started_at=0.0),
    )
    assert callback is not None, "an observing fixture must compose a callback"
    before = len(_captured)
    callback("a line")
    assert len(_captured) == before + 1, "one line must emit exactly one event"
    return _captured[-1]


_captured: list[ExecEvent] = []


def _observed_event() -> ExecEvent:
    """Emit one line from the populated fixture and return its event."""
    _captured.clear()
    return _emit_one_line(_make_observation((_captured.append,)))


class TestEveryHoistedFieldIsPopulated:
    """The fixtures must not let a hoisted field pass as ``None == None``.

    The parity comparisons this module has always made are only meaningful for
    a field the fixture actually populates. While ``cwd``, ``env``,
    ``env_mode``, ``resolved_path``, and ``capture_mode`` were all left absent,
    a production change that emptied any of them kept every comparison true, so
    nothing here could have caught it. These guards read the field set off the
    two declarations, so the shared fields are exactly the ones both types
    declare and no list can drift.
    """

    def test_shared_field_set_covers_the_hoisted_metadata_and_not_lines(
        self,
    ) -> None:
        """The derived intersection names the hoisted fields and no line ones.

        A guard whose subject set had collapsed to nothing would pass every
        per-field check below without testing anything.
        """
        assert _SHARED_FIELDS, (
            "the emitter and the event must share fields for this guard to mean "
            f"anything; emitter={sorted(_EMITTER_FIELDS)!r}, "
            f"event={sorted(_EVENT_FIELDS)!r}"
        )
        missing = _HOISTED_METADATA - _SHARED_FIELDS
        assert not missing, (
            f"the hoisted metadata fields must all be shared; missing {missing!r}"
        )
        leaked = _SHARED_FIELDS & _LINE_SPECIFIC_FIELDS
        assert not leaked, (
            "phase, line, and timestamp are what a line event varies in, so "
            f"they must not be in the hoisted intersection: {sorted(leaked)!r}"
        )

    def test_every_shared_field_is_populated_on_the_observed_fixture(self) -> None:
        """Each shared field carries a real value in the populated fixture.

        ``None`` is the value a broken hoist leaves behind, so it is exactly
        what this rejects — one field at a time, named in the failure.
        """
        values = _fields(_observed_event())

        emptied = sorted(name for name in _SHARED_FIELDS if values[name] is None)
        assert not emptied, (
            "the observed fixture must populate every field the emitter binds; "
            f"these were None: {emptied!r}"
        )

    def test_shared_fields_are_mutually_distinct(self) -> None:
        """No two shared fields carry the same value in the fixture.

        A fixture that reused one value would let a defect that copied the
        wrong field pass, because the comparison it feeds would still hold.
        """
        values = _fields(_observed_event())

        names = sorted(_SHARED_FIELDS)
        collisions = [
            (left, right)
            for index, left in enumerate(names)
            for right in names[index + 1 :]
            if values[left] == values[right]
        ]
        assert not collisions, (
            "shared fixture fields must be distinguishable, or a swapped pair "
            f"would compare equal; collided: {collisions!r}"
        )

    def test_a_conditional_partial_hoist_is_caught_by_the_oracle(self) -> None:
        """A hoist that clears ``cwd`` only when ``env`` is absent is rejected.

        This is the defect the independent-metadata strategy exists to reach,
        and it needs an observation whose two fields disagree: a wholly absent
        fixture cannot show it, because ``cwd`` is already ``None`` there. The
        control therefore binds a working directory onto an env-less
        observation, so the fault has something to clear, and drives the real
        composed callback alongside generic emission.

        The clean run passes the property's shared comparison. With the fault
        installed, that comparison rejects the line event and names ``cwd`` —
        the same rejection a generated partial-metadata case receives.
        """
        bare = dc.replace(
            _make_bare_observation((_captured.append,)),
            cwd=pathlib.Path("/prop/workdir"),
        )

        _captured.clear()
        _emit_one_line(bare)
        bare.emit("stdout", _EventDetails(pid=4242, line="a line"))
        _assert_oracle_parity(_captured)

        _captured.clear()
        with faults.installed("cwd_cleared_when_env_absent"):
            # Composed inside the block: the fault replaces the emitter
            # factory, and a callback composed before it would hold the real
            # emitter.
            _emit_one_line(bare)
            bare.emit("stdout", _EventDetails(pid=4242, line="a line"))

        with pytest.raises(AssertionError, match="field 'cwd' diverged"):
            _assert_oracle_parity(_captured)

    def test_the_absent_fixture_reports_none_rather_than_substituting(self) -> None:
        """A genuinely unbound run still reports ``None`` for each field.

        This is the other half of the guard: the fixture change populates real
        values rather than papering over absence, so absence is still reported
        honestly.
        """
        _captured.clear()
        event = _emit_one_line(_make_bare_observation((_captured.append,)))
        values = _fields(event)

        # Only the metadata that can be absent is checked: program, argv,
        # project, and exec_id are bound by the command and the observation
        # factory, so they are present even on this fixture.
        substituted = sorted(
            name for name in _ABSENT_WHEN_UNBOUND if values[name] is not None
        )
        assert not substituted, (
            "an observation with no working directory, environment, or binding "
            f"must emit None for those fields; these were set: {substituted!r}"
        )


class TestLineEventPayloadParity:
    """A line event equals what generic emission builds for the same state."""

    def test_line_event_matches_generic_emit_field_for_field(self) -> None:
        """Every declared field agrees with the generic emission oracle.

        Both events come from one observation under a fixed clock, so the
        comparison is exact — including ``timestamp``, which must equal the
        single clock reading rather than merely being plausible.
        """
        captured: list[ExecEvent] = []
        observation = _make_observation((captured.append,))

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(
                stream="stdout", pid=4242, on_line=None, started_at=0.0
            ),
        )
        assert callback is not None
        callback("a line")
        observation.emit("stdout", _EventDetails(pid=4242, line="a line"))

        assert len(captured) == 2
        line_event, generic_event = captured
        line_fields = _fields(line_event)
        generic_fields = _fields(generic_event)

        assert line_fields.keys() == generic_fields.keys(), (
            "the hoist must not add or remove declared ExecEvent fields"
        )
        for name, generic_value in generic_fields.items():
            assert line_fields[name] == generic_value, (
                f"field {name!r} diverged from the generic emission oracle"
            )

    def test_line_event_carries_the_pinned_clock_reading(self) -> None:
        """The clock is read exactly once per line, and the reading is kept."""
        readings = iter([10.0, 20.0, 30.0])
        captured: list[ExecEvent] = []
        observation = _make_observation(
            (captured.append,), clock=lambda: next(readings)
        )

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(stream="stderr", pid=7, on_line=None, started_at=0.0),
        )
        assert callback is not None
        callback("one")
        callback("two")

        assert [event.timestamp for event in captured] == [10.0, 20.0]

    def test_each_line_event_is_a_distinct_frozen_object(self) -> None:
        """Per-line events are separate objects, and mutation is refused."""
        captured: list[ExecEvent] = []
        observation = _make_observation((captured.append,))

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(stream="stdout", pid=1, on_line=None, started_at=0.0),
        )
        assert callback is not None
        callback("first")
        callback("second")

        assert len(captured) == 2
        assert captured[0] is not captured[1], (
            "a reused event object would corrupt retained asynchronous payloads"
        )
        assert captured[0].line == "first"
        assert captured[1].line == "second", (
            "emitting a later line must not rewrite an earlier event"
        )
        with pytest.raises(dc.FrozenInstanceError):
            captured[0].line = "mutated"  # ty: ignore[invalid-assignment]

    def test_absent_pid_is_preserved_not_coerced(self) -> None:
        """A ``None`` PID stays ``None`` rather than being asserted or coerced."""
        captured: list[ExecEvent] = []
        observation = _make_observation((captured.append,))

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(
                stream="stdout", pid=None, on_line=None, started_at=0.0
            ),
        )
        assert callback is not None
        callback("a line")

        assert captured[0].pid is None

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_phase_follows_the_stream(self, stream: LineStreamName) -> None:
        """Each stream's events carry that stream's phase."""
        captured: list[ExecEvent] = []
        observation = _make_observation((captured.append,))
        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(stream=stream, pid=1, on_line=None, started_at=0.0),
        )
        assert callback is not None
        callback("line")

        assert captured[0].phase == stream

    def test_exec_id_is_shared_across_lines_of_one_stream(self) -> None:
        """Every line of one observation shares that execution's token."""
        token = ExecId(uuid.uuid4())
        captured: list[ExecEvent] = []
        observation = _make_observation((captured.append,), exec_id=token)

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(stream="stdout", pid=1, on_line=None, started_at=0.0),
        )
        assert callback is not None
        callback("one")
        callback("two")

        assert [event.exec_id for event in captured] == [token, token]

    def test_on_line_only_path_still_delivers_every_line(self) -> None:
        """With no observe hooks, the caller's hook still sees every line."""
        seen: list[str] = []
        observation = _make_observation()

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(
                stream="stdout",
                pid=1,
                on_line=lambda event: seen.append(event.text),
                started_at=0.0,
            ),
        )
        assert callback is not None
        callback("hello")

        assert seen == ["hello"], "the caller's on_line must still see every line"

    def test_no_hooks_and_no_on_line_stays_callback_free(self) -> None:
        """The zero-observer path allocates no callback and reads no clock."""
        clock_calls = 0

        def clock() -> float:
            """Count the read, then answer a fixed reading."""
            nonlocal clock_calls
            clock_calls += 1
            return 0.0

        observation = _make_observation(clock=clock)
        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(stream="stdout", pid=1, on_line=None, started_at=0.0),
        )

        assert callback is None, (
            "no observe hooks and no on_line must keep the no-callback path"
        )
        assert clock_calls == 0, "preparation must not read the clock"

    def test_preparation_does_not_emit(self) -> None:
        """Preparing a callback emits nothing; only lines do."""
        captured: list[ExecEvent] = []
        observation = _make_observation((captured.append,))

        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(stream="stdout", pid=1, on_line=None, started_at=0.0),
        )
        assert callback is not None

        assert not captured, "preparation must not emit an event"

    def test_echo_stream_values_match_the_phase_literals(self) -> None:
        """The echo-stream members and the phase literals agree by value."""
        assert EchoStream.STDOUT == "stdout"
        assert EchoStream.STDERR == "stderr"
