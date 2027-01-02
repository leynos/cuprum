"""Fixture-population guards for the hoisted line-event metadata.

The line-event parity tests compare a callback-built event with generic
emission. Those comparisons can only catch a broken hoist for fields the
fixture actually populates. These guards derive the shared field set from the
emitter and event declarations, and require every hoisted metadata field to be
populated, mutually distinct, and honestly absent when unbound.

Split from :mod:`cuprum.unittests.test_line_event_emission_parity` so each
module stays within the repository's 400-line ceiling.
"""

from __future__ import annotations

import dataclasses as dc
import pathlib

import pytest

from cuprum._line_callbacks import _compose_line_callbacks, _LineEmissionContext
from cuprum._line_event_emitter import _LineEventEmitter
from cuprum._pipeline_types import _EventDetails, _StageObservation
from cuprum.events import ExecEvent
from cuprum.unittests.test_line_event_emission_support import (
    _fields,
    _make_bare_observation,
    _make_observation,
)
from cuprum.unittests.test_line_event_emission_support_props import (
    _assert_oracle_parity,
)
from tests.helpers.event_parity import faults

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


@pytest.fixture
def captured() -> list[ExecEvent]:
    """Return a fresh event list owned by one test."""
    return []


def _emit_one_line(
    observation: _StageObservation, captured: list[ExecEvent]
) -> ExecEvent:
    """Drive one line through the composed callback and return the event."""
    callback = _compose_line_callbacks(
        observation,
        _LineEmissionContext(
            stream="stdout",
            pid=4242,
            on_line=None,
            started_at=0.0,
            cancelled=lambda: False,
        ),
    )
    assert callback is not None, "an observing fixture must compose a callback"
    before = len(captured)
    callback("a line")
    assert len(captured) == before + 1, "one line must emit exactly one event"
    return captured[-1]


def _observed_event(captured: list[ExecEvent]) -> ExecEvent:
    """Emit one line from the populated fixture and return its event."""
    return _emit_one_line(_make_observation((captured.append,)), captured)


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

    def test_every_shared_field_is_populated_on_the_observed_fixture(
        self, captured: list[ExecEvent]
    ) -> None:
        """Each shared field carries a real value in the populated fixture.

        ``None`` is the value a broken hoist leaves behind, so it is exactly
        what this rejects — one field at a time, named in the failure.
        """
        values = _fields(_observed_event(captured))

        emptied = sorted(name for name in _SHARED_FIELDS if values[name] is None)
        assert not emptied, (
            "the observed fixture must populate every field the emitter binds; "
            f"these were None: {emptied!r}"
        )

    def test_shared_fields_are_mutually_distinct(
        self, captured: list[ExecEvent]
    ) -> None:
        """No two shared fields carry the same value in the fixture.

        A fixture that reused one value would let a defect that copied the
        wrong field pass, because the comparison it feeds would still hold.
        """
        values = _fields(_observed_event(captured))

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

    def test_a_conditional_partial_hoist_is_caught_by_the_oracle(
        self, captured: list[ExecEvent]
    ) -> None:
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
            _make_bare_observation((captured.append,)),
            cwd=pathlib.Path("/prop/workdir"),
        )

        _emit_one_line(bare, captured)
        bare.emit("stdout", _EventDetails(pid=4242, line="a line"))
        _assert_oracle_parity(captured)

        faulted: list[ExecEvent] = []
        faulted_bare = dc.replace(
            _make_bare_observation((faulted.append,)),
            cwd=pathlib.Path("/prop/workdir"),
        )
        with faults.installed("cwd_cleared_when_env_absent"):
            # Composed inside the block: the fault replaces the emitter
            # factory, and a callback composed before it would hold the real
            # emitter.
            _emit_one_line(faulted_bare, faulted)
            faulted_bare.emit("stdout", _EventDetails(pid=4242, line="a line"))

        with pytest.raises(AssertionError, match="field 'cwd' diverged"):
            _assert_oracle_parity(faulted)

    def test_the_absent_fixture_reports_none_rather_than_substituting(
        self, captured: list[ExecEvent]
    ) -> None:
        """A genuinely unbound run still reports ``None`` for each field.

        This is the other half of the guard: the fixture change populates real
        values rather than papering over absence, so absence is still reported
        honestly.
        """
        event = _emit_one_line(_make_bare_observation((captured.append,)), captured)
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
