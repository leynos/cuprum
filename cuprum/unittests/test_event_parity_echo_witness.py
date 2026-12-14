"""The echo witness must prove each contributor's text appears exactly once.

A pipeline's stderr and a concurrent pair's stdout share one echo sink, and the
order their chunks interleave in is not fixed. The witness therefore cannot
require each contributor's text to be contiguous, but it must still reject a
duplicate or an omission. Counting substrings and comparing total lengths did
neither: two copies of one contributor's text with another omitted left both
sums unchanged, so the witness passed a sink it should have rejected. These
tests pin the interleaving comparison against deterministic positive and
negative controls, each naming the contribution it is about so that a general
rewrite cannot pass by accident.
"""

from __future__ import annotations

import pytest

from tests.helpers.event_parity.echo_witness import (
    _ECHO_MISMATCH,
    _echo_problems,
    _is_interleaving,
)

# Two contributors whose texts cannot be confused: no line text in the workload
# is a substring of another, and these keep that property for the control.
_A = "a-one\na-two\n"
_B = "b-one\nb-two\n"


@pytest.mark.parametrize(
    ("echoed", "contributors", "reason"),
    [
        pytest.param(
            _A + _B,
            (_A, _B),
            "each contribution in full, in order",
            id="A-then-B",
        ),
        pytest.param(
            _B + _A,
            (_A, _B),
            "each contribution in full, reversed",
            id="B-then-A",
        ),
        pytest.param(
            "a-one\nb-one\na-two\nb-two\n",
            (_A, _B),
            "the two contributions interleaved by chunk",
            id="interleaved",
        ),
        pytest.param(
            _A[:4] + _B[:4] + _A[4:] + _B[4:],
            (_A, _B),
            "each contribution split into two, alternating",
            id="split-contributions",
        ),
    ],
)
def test_a_valid_interleaving_is_accepted(
    echoed: str,
    contributors: tuple[str, ...],
    reason: str,
) -> None:
    """Every interleaving of the whole contributions passes, contiguous or not."""
    assert _is_interleaving(echoed, contributors), (
        f"a sink that is {reason} must be accepted, not rejected; got {echoed!r}"
    )
    assert _echo_problems(echoed, contributors, wants=True) is None, (
        f"a sink that is {reason} must report no problem"
    )


def test_a_duplicated_contributor_is_rejected() -> None:
    """Two copies of one contribution with the other missing must fail.

    This is the case the substring-count witness accepted: it counted two
    matches and a matching total length while ``b`` never appeared.
    """
    echoed = _A + _A

    assert not _is_interleaving(echoed, (_A, _B)), (
        "a sink holding two copies of one contribution and none of the other "
        "must be rejected; its total length does not prove both appeared"
    )
    assert _echo_problems(echoed, (_A, _B), wants=True) == _ECHO_MISMATCH, (
        "a duplicated contributor must be reported by the echo witness"
    )


def test_an_omitted_contributor_is_rejected() -> None:
    """One contribution missing while the other appears twice must fail."""
    echoed = _B + _B

    assert not _is_interleaving(echoed, (_A, _B)), (
        "a sink that omits one contributor must be rejected even though the "
        "other appears the right number of times"
    )
    assert _echo_problems(echoed, (_A, _B), wants=True) == _ECHO_MISMATCH, (
        "an omitted contributor must be reported by the echo witness"
    )


def test_a_truncated_contribution_is_rejected() -> None:
    """A contribution present but cut short must fail, not merely its absence."""
    echoed = _A[:-1] + _B

    assert not _is_interleaving(echoed, (_A, _B)), (
        "a truncated contribution must be rejected even when the other is whole"
    )


def test_text_no_contribution_wrote_is_rejected() -> None:
    """A sink longer than the contributions account for must fail."""
    echoed = _A + _B + "extra\n"

    assert not _is_interleaving(echoed, (_A, _B)), (
        "a sink carrying text no contribution wrote must be rejected"
    )
