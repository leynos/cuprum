"""Unit tests for the observed-expansion budget.

The streaming reader charges every accepted chunk through
``ExpansionBudget.consume``; these cases pin its acceptance boundary and both
rejection branches so a removed or inverted guard fails a test.
"""

from __future__ import annotations

import pytest

from benchmarks._archive_limits import ArchiveLimits, ExpansionBudget


def _budget() -> ExpansionBudget:
    """Return a budget with small ceilings for boundary cases."""
    return ExpansionBudget(
        limits=ArchiveLimits(max_member_bytes=8, max_total_bytes=10, max_members=4),
    )


def test_consume_charges_a_chunk_within_both_limits() -> None:
    """An accepted charge advances the archive total by the chunk size."""
    budget = _budget()

    budget.consume(member_name="baseline.json", member_bytes=4, chunk_bytes=4)

    assert budget.total_bytes == 4, (
        "an in-limit chunk must be charged to the archive total"
    )


def test_consume_accepts_a_charge_exactly_at_the_aggregate_limit() -> None:
    """A charge landing exactly on the archive ceiling is accepted."""
    budget = _budget()
    budget.consume(member_name="first.json", member_bytes=8, chunk_bytes=8)

    budget.consume(member_name="second.json", member_bytes=2, chunk_bytes=2)

    assert budget.total_bytes == 10, (
        "the aggregate ceiling itself must remain acceptable"
    )


def test_consume_rejects_a_member_above_its_ceiling() -> None:
    """A member overrun raises without advancing the archive total."""
    budget = _budget()

    with pytest.raises(ValueError, match="exceeds 8 expanded bytes"):
        budget.consume(member_name="oversized.json", member_bytes=9, chunk_bytes=1)

    assert budget.total_bytes == 0, (
        "a rejected member charge must not advance the archive total"
    )


def test_consume_rejects_a_charge_above_the_aggregate_ceiling() -> None:
    """An aggregate overrun raises without charging the rejected chunk."""
    budget = _budget()
    budget.consume(member_name="first.json", member_bytes=8, chunk_bytes=8)

    with pytest.raises(ValueError, match="expanded size exceeds 10 bytes"):
        budget.consume(member_name="second.json", member_bytes=3, chunk_bytes=3)

    assert budget.total_bytes == 8, (
        "the archive total must keep only the charges accepted before the failure"
    )
