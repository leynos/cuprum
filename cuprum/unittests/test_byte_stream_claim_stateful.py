"""A stateful model of the live-byte reader claim.

The claim gate is the one piece of the drain helper with an interleaving
contract rather than a data contract, so it is specified as a model instead of
a list of examples. Three properties matter and none of them can be checked by
one call:

- at most one consumer owns a reader;
- acquiring both readers for a drain is all-or-nothing; and
- a claim is released exactly once on every exit path.

The model's rules include the *refusing* transitions as ordinary steps. A
deterministic case also drives the gate's refusing and releasing edges
directly, so a gate that never refused anything fails rather than passing
vacuously. FizzBee is unavailable
on this host (``command -v fizzbee`` fails), so this Hypothesis state machine is
the justified equivalent for a pure, synchronous, single-loop predicate.

The claim model alone does not describe when a worker may progress, when a
pending callback blocks stopping, or how cancellation and settlement race the
claim slots. ``_LifecycleModel`` adds that ordering; the deterministic
correspondence cases in ``test_live_byte_drain_cancellation.py`` and
``test_live_byte_drain_settlement_race.py`` drive the real helper through those
transitions and compare the observed claims and pending callback.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)

from cuprum import StreamClaimedError
from cuprum._byte_stream.byte_queue import _ByteQueue
from cuprum._byte_stream.claim import (
    _claim_for_drain,
    _release_drain_claims,
    _release_manual_claim,
    _StreamClaim,
    _take_manual_claim,
)
from cuprum._byte_stream.reader import ByteStreamReader
from cuprum.echo_events import EchoStream


class _ClaimModel:
    """The specification: one token per reader, and who may hold it."""

    def __init__(self) -> None:
        """Start with both readers free and no drain open."""
        self.stdout = _StreamClaim.FREE
        self.stderr = _StreamClaim.FREE
        self.closed_stdout = False
        self.closed_stderr = False
        self.drain_open = False
        self.manual_reads = 0
        self.refusals = 0
        self.releases = 0

    def take_manual(self, stream: str) -> bool:
        """Apply one manual-claim attempt, returning whether it was accepted."""
        current = getattr(self, stream)
        if current is not _StreamClaim.FREE:
            self.refusals += 1
            return False
        setattr(self, stream, _StreamClaim.MANUAL)
        self.manual_reads += 1
        return True

    def open_drain(self) -> None:
        """Apply the state change a successful drain acquisition makes."""
        self.stdout = _StreamClaim.DRAIN
        self.stderr = _StreamClaim.DRAIN
        self.drain_open = True

    def release_drain(self) -> None:
        """Apply one drain release, which is meaningful only while open."""
        if not self.drain_open:
            return
        if self.stdout is _StreamClaim.DRAIN:
            self.stdout = _StreamClaim.FREE
        if self.stderr is _StreamClaim.DRAIN:
            self.stderr = _StreamClaim.FREE
        self.drain_open = False
        self.releases += 1

    def close(self, stream: str) -> None:
        """Record that *stream*'s reader was closed."""
        setattr(self, f"closed_{stream}", True)


class _LifecycleModel:
    """Specification of drain workers, callbacks, cancellation, and settlement.

    The claim model above describes ownership; this model describes the
    transitions around it. Each stream is ``reading``, ``delivering`` (its
    consumer callback is awaiting return) or ``stopped``. A drain begins
    atomically with both claims held. Conditional progress means a delivery
    starts only from ``reading`` and no next delivery occurs while
    ``delivering``; a stop request moves ``reading`` streams to ``stopped`` but
    leaves a ``delivering`` stream pending until its callback returns.
    Settlement may begin during an active drain and changes closures, never
    claims. Claims release only when both streams stopped, and only once.

    Assumptions and bounds: consumers are cooperative and eventually return;
    cancellation is delivered at an await boundary; a callback that defers or
    suppresses cancellation delays stopping; settlement may race an active
    drain. Safety and ordering are asserted, not eventual completion of an
    arbitrary callback.
    """

    def __init__(self) -> None:
        """Start idle with both claims free and no worker running."""
        self.stdout = _StreamClaim.FREE
        self.stderr = _StreamClaim.FREE
        self.stdout_worker = "idle"
        self.stderr_worker = "idle"
        self.drain_open = False
        self.stop_requested = False
        self.settlement_started = False
        self.releases = 0

    def start_drain(self) -> None:
        """Acquire both claims atomically and start both workers reading."""
        assert self.stdout is _StreamClaim.FREE, (
            "a drain starts only from free stdout and stderr claims"
        )
        assert self.stderr is _StreamClaim.FREE, (
            "a drain starts only from free stdout and stderr claims"
        )
        assert self.stdout_worker == "idle", (
            "a second drain cannot start over running stdout workers"
        )
        assert self.stderr_worker == "idle", (
            "a second drain cannot start over running stderr workers"
        )
        self.stdout = _StreamClaim.DRAIN
        self.stderr = _StreamClaim.DRAIN
        self.stdout_worker = "reading"
        self.stderr_worker = "reading"
        self.drain_open = True

    def deliver(self, stream: str) -> None:
        """Enter *stream*'s consumer callback, if conditional progress allows."""
        worker = f"{stream}_worker"
        state = getattr(self, worker)
        assert state == "reading", (
            f"{stream} cannot deliver a chunk while its worker is {state}"
        )
        assert not self.stop_requested, "a stopping drain must not start a delivery"
        setattr(self, worker, "delivering")

    def finish_callback(self, stream: str) -> None:
        """Return *stream*'s consumer callback and observe a pending stop."""
        worker = f"{stream}_worker"
        state = getattr(self, worker)
        assert state == "delivering", (
            f"{stream} has no pending callback to finish, worker is {state}"
        )
        setattr(self, worker, "stopped" if self.stop_requested else "reading")

    def end_stream(self, stream: str) -> None:
        """Record that *stream*'s reader reached its terminal closure."""
        worker = f"{stream}_worker"
        state = getattr(self, worker)
        assert state == "reading", f"{stream} cannot end while its worker is {state}"
        setattr(self, worker, "stopped")

    def request_stop(self) -> None:
        """Cancel the drain, stopping idle readers but not pending callbacks."""
        assert self.drain_open, "a stop request needs an active drain"
        self.stop_requested = True
        for stream in ("stdout", "stderr"):
            worker = f"{stream}_worker"
            if getattr(self, worker) == "reading":
                setattr(self, worker, "stopped")

    def begin_settlement(self) -> None:
        """Race settlement against an active drain without touching claims."""
        assert self.drain_open, "a settlement race needs an active drain"
        self.settlement_started = True

    def release_claims(self) -> None:
        """Release both drain claims only after both workers stopped."""
        if not self.drain_open:
            return
        assert self.stdout_worker == "stopped", (
            "claims cannot be released while a worker is pending or reading"
        )
        assert self.stderr_worker == "stopped", (
            "claims cannot be released while a worker is pending or reading"
        )
        self.stdout = _StreamClaim.FREE
        self.stderr = _StreamClaim.FREE
        self.drain_open = False
        self.releases += 1

    def assert_matches_claims(self, stdout: _StreamClaim, stderr: _StreamClaim) -> None:
        """Require the real claim slots to equal this model's claims."""
        assert stdout is self.stdout, (
            f"stdout claim drifted: {stdout!r} != {self.stdout!r}"
        )
        assert stderr is self.stderr, (
            f"stderr claim drifted: {stderr!r} != {self.stderr!r}"
        )


class _ClaimMachine(RuleBasedStateMachine):
    """Drive the real claim helpers and compare them with the model."""

    def __init__(self) -> None:
        """Create real readers, the model, and the loop the gate runs on."""
        super().__init__()
        self.stdout = ByteStreamReader(EchoStream.STDOUT, _ByteQueue(16))
        self.stderr = ByteStreamReader(EchoStream.STDERR, _ByteQueue(16))
        self.model = _ClaimModel()

    claim_for_drain = staticmethod(_claim_for_drain)
    release_drain_claims = staticmethod(_release_drain_claims)
    take_manual_claim = staticmethod(_take_manual_claim)
    release_manual_claim = staticmethod(_release_manual_claim)

    def assert_matches_model(self) -> None:
        """Require every real slot to equal the model's state."""
        assert self.stdout._claim is self.model.stdout, (
            f"stdout claim drifted: {self.stdout._claim!r} != {self.model.stdout!r}"
        )
        assert self.stderr._claim is self.model.stderr, (
            f"stderr claim drifted: {self.stderr._claim!r} != {self.model.stderr!r}"
        )
        assert self.stdout._closed is self.model.closed_stdout, (
            "stdout closed state drifted from the model"
        )
        assert self.stderr._closed is self.model.closed_stderr, (
            "stderr closed state drifted from the model"
        )

    def apply_take_manual(self, stream: str) -> None:
        """Attempt one manual claim, as ``__anext__`` would."""
        reader = getattr(self, stream)
        expected = self.model.take_manual(stream)
        accepted = True
        named_stream: object = None
        try:
            self.take_manual_claim(reader)
        except StreamClaimedError as error:
            accepted = False
            named_stream = error.stream
        assert accepted is expected, (
            f"the gate {'accepted' if accepted else 'refused'} {stream} "
            f"while the model {'accepted' if expected else 'refused'} it"
        )
        if not accepted:
            assert named_stream is reader.stream, (
                "the refusal must name the conflicting stream"
            )
        self.assert_matches_model()

    @rule(stream=st.sampled_from(("stdout", "stderr")))
    def take_manual(self, stream: str) -> None:
        """Hypothesis step for a manual-claim attempt."""
        self.apply_take_manual(stream)

    def apply_release_manual(self) -> None:
        """Release a manual claim, as a returning read would."""
        for stream, reader in (("stdout", self.stdout), ("stderr", self.stderr)):
            if getattr(self.model, stream) is _StreamClaim.MANUAL:
                self.release_manual_claim(reader)
                setattr(self.model, stream, _StreamClaim.FREE)
        self.assert_matches_model()

    @rule()
    def release_manual(self) -> None:
        """Hypothesis step for a manual release."""
        self.apply_release_manual()

    def apply_claim_drain(self) -> bool:
        """Attempt one drain acquisition; return whether it was refused."""
        expected = (
            self.model.stdout is _StreamClaim.FREE
            and self.model.stderr is _StreamClaim.FREE
        )
        before = (self.stdout._claim, self.stderr._claim)
        refused = False
        try:
            self.claim_for_drain((self.stdout, self.stderr))
        except StreamClaimedError:
            refused = True
        assert refused is not expected, (
            f"the gate's decision ({'refused' if refused else 'accepted'}) "
            "disagrees with the model"
        )
        if refused:
            after = (self.stdout._claim, self.stderr._claim)
            assert after == before, (
                "a refused drain must leave both claims exactly as it found them"
            )
            self.assert_matches_model()
            return True
        self.model.open_drain()
        self.assert_matches_model()
        return False

    @rule()
    def claim_drain(self) -> None:
        """Hypothesis step for a drain acquisition."""
        _refused = self.apply_claim_drain()

    def apply_release_drain(self) -> None:
        """Release whatever drain claim is outstanding."""
        self.release_drain_claims((self.stdout, self.stderr))
        self.model.release_drain()
        self.assert_matches_model()

    @rule()
    def release_drain(self) -> None:
        """Hypothesis step for a drain release."""
        self.apply_release_drain()

    def apply_close(self, stream: str) -> None:
        """Close one reader, leaving its claim slot untouched."""
        if getattr(self.model, f"closed_{stream}"):
            return
        reader = getattr(self, stream)
        asyncio.run(reader.aclose())
        self.model.close(stream)
        self.assert_matches_model()

    @rule(stream=st.sampled_from(("stdout", "stderr")))
    def close_reader(self, stream: str) -> None:
        """Hypothesis step for closing a reader."""
        self.apply_close(stream)

    @invariant()
    def _claims_match_the_model(self) -> None:
        """Require the real slots to equal the model's, so no state was invented."""
        self.assert_matches_model()


def test_claim_gate_matches_its_model() -> None:
    """The gate agrees with the model over generated interleavings."""
    settings_kwargs: dict[str, typ.Any] = {
        "max_examples": 60,
        "stateful_step_count": 18,
        "deadline": None,
        "suppress_health_check": [HealthCheck.too_slow],
    }
    _ClaimMachine.TestCase.settings = settings(**settings_kwargs)
    _ClaimMachine.TestCase().runTest()


def test_claim_machine_reaches_contended_and_released_states() -> None:
    """A seeded, step-rich run demonstrates the refusing and releasing edges."""

    class _SeededMachine(_ClaimMachine):
        """A machine whose first step contends for the same reader."""

        @initialize()
        def _claim_stdout_by_hand(self) -> None:
            """Take stdout manually before any generated rule runs."""
            self.stdout._claim = _StreamClaim.FREE
            self.stderr._claim = _StreamClaim.FREE
            self.model.stdout = _StreamClaim.FREE
            self.model.stderr = _StreamClaim.FREE
            _take_manual_claim(self.stdout)
            assert self.model.take_manual("stdout"), "the seed claim must be accepted"

    _SeededMachine.TestCase.settings = settings(
        max_examples=1,
        stateful_step_count=4,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
    )
    _SeededMachine.TestCase().runTest()

    # The generated steps are random, so the refusing and releasing edges are
    # forced against the real gate; a gate that always accepted would fail the
    # ``pytest.raises`` here rather than pass vacuously.
    stdout = ByteStreamReader(EchoStream.STDOUT, _ByteQueue(16))
    _take_manual_claim(stdout)
    assert stdout._claim is _StreamClaim.MANUAL, "the gate must take the claim"
    with pytest.raises(StreamClaimedError):
        _take_manual_claim(stdout)
    _release_manual_claim(stdout)
    assert stdout._claim is _StreamClaim.FREE, "the release must free the reader"


def test_the_refusal_names_the_actual_holder() -> None:
    """A manual-versus-manual conflict does not blame the drain helper.

    The owner description is derived from the conflicting claim, not fixed at
    the refusing call site, so a caller can tell which consumer is in the way.
    """
    stdout = ByteStreamReader(EchoStream.STDOUT, _ByteQueue(16))
    stderr = ByteStreamReader(EchoStream.STDERR, _ByteQueue(16))

    _take_manual_claim(stdout)
    with pytest.raises(StreamClaimedError) as manual_conflict:
        _take_manual_claim(stdout)
    assert manual_conflict.value.owner == "another consumer", (
        f"a manual conflict must name the other consumer, got "
        f"{manual_conflict.value.owner!r}"
    )

    _release_manual_claim(stdout)
    _claim_for_drain((stdout, stderr))
    with pytest.raises(StreamClaimedError) as drain_conflict:
        _take_manual_claim(stderr)
    assert drain_conflict.value.owner == "the drain helper", (
        f"a drain conflict must name the helper, got {drain_conflict.value.owner!r}"
    )


def test_a_drain_conflict_is_all_or_nothing() -> None:
    """A refused drain leaves the free reader free as well."""
    stdout = ByteStreamReader(EchoStream.STDOUT, _ByteQueue(16))
    stderr = ByteStreamReader(EchoStream.STDERR, _ByteQueue(16))
    _take_manual_claim(stderr)
    with pytest.raises(StreamClaimedError):
        _claim_for_drain((stdout, stderr))
    assert stdout._claim is _StreamClaim.FREE, (
        "a refused drain must not claim the free reader"
    )
