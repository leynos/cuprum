"""Negative controls for the stateful claim model.

The state machine in :mod:`cuprum.unittests.test_byte_stream_claim_stateful`
is only evidence if it rejects a faulty gate. These deterministic cases seed
three plausible faults into the same correspondence harness and assert it
fails: non-atomic acquisition, releasing claims after a refusal, and a stale
second drain release clearing a later manual claim.
"""

from __future__ import annotations

import typing as typ

import pytest

from cuprum import StreamClaimedError
from cuprum._byte_stream.claim import (
    _claim_for_drain,
    _StreamClaim,
)
from cuprum.unittests.test_byte_stream_claim_stateful import _ClaimMachine

if typ.TYPE_CHECKING:
    from cuprum import ByteStreamReader


def _non_atomic_claim(readers: tuple[ByteStreamReader, ...]) -> None:
    """Faulty gate that mutates each free reader before checking the next."""
    for reader in readers:
        if reader._claim is not _StreamClaim.FREE:
            raise StreamClaimedError(reader.stream, owner="another consumer")
        reader._claim = _StreamClaim.DRAIN


def _release_after_refusal(readers: tuple[ByteStreamReader, ...]) -> None:
    """Faulty gate that clears existing claims when acquisition is refused."""
    try:
        _claim_for_drain(readers)
    except StreamClaimedError:
        for reader in readers:
            reader._claim = _StreamClaim.FREE
        raise


def _release_everything(readers: tuple[ByteStreamReader, ...]) -> None:
    """Faulty release that clears a manual claim as well as drain claims."""
    for reader in readers:
        reader._claim = _StreamClaim.FREE


class _NonAtomicMachine(_ClaimMachine):
    """Inject non-atomic acquisition into the correspondence harness."""

    claim_for_drain = staticmethod(_non_atomic_claim)


class _ReleaseOnRefusalMachine(_ClaimMachine):
    """Inject destructive refusal into the correspondence harness."""

    claim_for_drain = staticmethod(_release_after_refusal)


class _StaleReleaseMachine(_ClaimMachine):
    """Inject unconditional release into the correspondence harness."""

    release_drain_claims = staticmethod(_release_everything)


def test_the_model_rejects_non_atomic_acquisition() -> None:
    """A partial claim left by a refused drain fails the correspondence check."""
    machine = _NonAtomicMachine()
    machine.apply_take_manual("stderr")
    with pytest.raises(AssertionError, match="refused drain must leave"):
        machine.apply_claim_drain()


def test_the_model_rejects_release_after_refusal() -> None:
    """Clearing claims on a refusal fails the correspondence check."""
    machine = _ReleaseOnRefusalMachine()
    machine.apply_take_manual("stdout")
    with pytest.raises(AssertionError, match="refused drain must leave"):
        machine.apply_claim_drain()


def test_the_model_rejects_a_stale_double_release() -> None:
    """A second drain release that clears a new manual claim is rejected."""
    machine = _StaleReleaseMachine()
    assert not machine.apply_claim_drain(), "the first acquisition must succeed"
    machine.apply_release_drain()
    machine.apply_take_manual("stdout")
    with pytest.raises(AssertionError, match="stdout claim drifted"):
        machine.apply_release_drain()


def test_release_drain_is_a_no_op_when_no_drain_is_open() -> None:
    """The real release is idempotent and never clears a later manual claim."""
    machine = _ClaimMachine()
    assert not machine.apply_claim_drain(), "the acquisition must succeed"
    machine.apply_release_drain()
    releases = machine.model.releases
    machine.apply_release_drain()
    assert machine.model.releases == releases, "a stale release must not count"
    machine.apply_take_manual("stdout")
    machine.apply_release_drain()
    assert machine.stdout._claim is _StreamClaim.MANUAL, (
        "a stale drain release must preserve a later manual claim"
    )
