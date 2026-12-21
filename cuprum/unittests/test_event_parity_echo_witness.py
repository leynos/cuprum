"""The echo witness must prove each contributor's text appears exactly once.

A pipeline's stderr and a concurrent pair's stdout share one echo sink, and the
order their chunks interleave in is not fixed. The witness therefore cannot
require each contributor's text to be contiguous, but it must still reject a
duplicate or an omission. Counting substrings and comparing total lengths did
neither: two copies of one contributor's text with another omitted left both
sums unchanged, so the witness passed a sink it should have rejected. These
tests pin the interleaving comparison against deterministic positive and
negative controls, each naming the contribution it is about so that a general
rewrite cannot pass by accident. Generated cases also cover ambiguous choices
when both contributors share a leading character, and a same-length sink that
duplicates one contributor while omitting another.
"""

from __future__ import annotations

import string

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.helpers.event_parity.echo_witness import (
    _ECHO_MISMATCH,
    _echo_problems,
    _is_interleaving,
)

_PROPERTY_SETTINGS = settings(
    max_examples=80,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow],
)

# Distinct alphabets keep the two contributors' characters distinguishable, so
# a same-length reordering is a real change to the sink.
_LOWERCASE = st.sampled_from(string.ascii_lowercase)
_DIGITS = st.sampled_from(string.digits)
_CONTRIBUTOR_A = st.text(alphabet=_LOWERCASE, min_size=1, max_size=4)
_CONTRIBUTOR_B = st.text(alphabet=_DIGITS, min_size=1, max_size=4)
_ANY_CHARACTER = st.sampled_from(string.ascii_lowercase + string.digits)
_SHARED_SUFFIX = st.text(alphabet=_ANY_CHARACTER, min_size=1, max_size=3)


def _shuffle(first: str, second: str, mask: list[bool]) -> str:
    """Return the interleaving of two texts selected by a boolean mask."""
    remaining = (first, second)
    taken = [0, 0]
    chosen: list[str] = []
    for prefer_first in mask:
        index = 0 if prefer_first else 1
        if taken[index] >= len(remaining[index]):
            index = 1 - index
        chosen.append(remaining[index][taken[index]])
        taken[index] += 1
    return "".join(chosen)


@st.composite
def _interleaved_pair(draw: st.DrawFn) -> tuple[str, tuple[str, str]]:
    """Draw two contributor texts and a valid shuffle of their characters."""
    first = draw(_CONTRIBUTOR_A)
    second = draw(_CONTRIBUTOR_B)
    total = len(first) + len(second)
    mask = draw(st.lists(st.booleans(), min_size=total, max_size=total))
    return _shuffle(first, second, mask), (first, second)


@st.composite
def _ambiguous_contributors(draw: st.DrawFn) -> tuple[str, str]:
    """Draw two shared-alphabet contributors with the same leading character."""
    lead = draw(_ANY_CHARACTER)
    return lead + draw(_SHARED_SUFFIX), lead + draw(_SHARED_SUFFIX)


@st.composite
def _ambiguous_interleaved_pair(draw: st.DrawFn) -> tuple[str, tuple[str, str]]:
    """Draw ambiguous contributors and a valid shuffle of their text."""
    first, second = draw(_ambiguous_contributors())
    total = len(first) + len(second)
    mask = draw(st.lists(st.booleans(), min_size=total, max_size=total))
    return _shuffle(first, second, mask), (first, second)


def _all_interleavings(first: str, second: str) -> set[str]:
    """Return every interleaving of two contributor texts, by brute force."""
    if not first:
        return {second}
    if not second:
        return {first}
    return {first[0] + rest for rest in _all_interleavings(first[1:], second)} | {
        second[0] + rest for rest in _all_interleavings(first, second[1:])
    }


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
        pytest.param(
            "acab",
            ("ab", "ac"),
            "two contributions with the same leading character, interleaved "
            "so a greedy match that takes from the wrong contributor fails",
            id="ambiguous-leading-character",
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


@_PROPERTY_SETTINGS
@given(pair=_interleaved_pair())
def test_every_generated_interleaving_is_accepted(
    pair: tuple[str, tuple[str, str]],
) -> None:
    """Any generated shuffle of two non-empty contributors is an interleaving."""
    echoed, contributors = pair

    assert _is_interleaving(echoed, contributors), (
        f"a valid interleaving of {contributors!r} must be accepted: {echoed!r}"
    )


@_PROPERTY_SETTINGS
@given(pair=_ambiguous_interleaved_pair())
def test_shared_alphabet_interleavings_are_accepted(
    pair: tuple[str, tuple[str, str]],
) -> None:
    """Shared alphabets make the witness choose between matching characters."""
    echoed, contributors = pair

    assert _is_interleaving(echoed, contributors), (
        f"a valid shared-alphabet interleaving of {contributors!r} must be "
        f"accepted: {echoed!r}"
    )


@st.composite
def _candidate_pair(draw: st.DrawFn) -> tuple[str, tuple[str, str]]:
    """Draw two contributors and an arbitrary candidate sink for them."""
    first, second = draw(_ambiguous_contributors())
    length = len(first) + len(second)
    candidate = draw(st.text(alphabet=_ANY_CHARACTER, min_size=0, max_size=length))
    return candidate, (first, second)


@_PROPERTY_SETTINGS
@given(pair=_candidate_pair())
def test_interleaving_matches_the_exhaustive_oracle(
    pair: tuple[str, tuple[str, str]],
) -> None:
    """The witness agrees with brute-force membership in the shuffle set."""
    candidate, contributors = pair
    expected = candidate in _all_interleavings(*contributors)

    assert _is_interleaving(candidate, contributors) == expected, (
        f"witness disagreed with the exhaustive oracle for {candidate!r} "
        f"against {contributors!r}"
    )


@_PROPERTY_SETTINGS
@given(pair=_interleaved_pair())
def test_generated_mutations_of_an_interleaving_are_rejected(
    pair: tuple[str, tuple[str, str]],
) -> None:
    """Duplicating, omitting, truncating, or extending breaks the invariant."""
    echoed, (first, second) = pair

    assert not _is_interleaving(echoed, (first, second, first)), (
        f"duplicating a contributor in {pair!r} must be rejected"
    )
    assert not _is_interleaving(echoed, (first,)), (
        f"omitting a contributor from {pair!r} must be rejected"
    )
    if len(first) > 1:
        assert not _is_interleaving(echoed, (first[:-1], second)), (
            f"truncating a contributor in {pair!r} must be rejected"
        )
    assert not _is_interleaving(echoed + first[0], (first, second)), (
        f"appending text to {pair!r} must be rejected"
    )


@st.composite
def _same_length_disjoint_pair(draw: st.DrawFn) -> tuple[str, str]:
    """Draw two same-length contributors over disjoint alphabets."""
    length = draw(st.integers(min_value=1, max_value=4))
    first = draw(st.text(alphabet=_LOWERCASE, min_size=length, max_size=length))
    second = draw(st.text(alphabet=_DIGITS, min_size=length, max_size=length))
    return first, second


@_PROPERTY_SETTINGS
@given(pair=_same_length_disjoint_pair())
def test_generated_same_length_duplicates_are_rejected(
    pair: tuple[str, str],
) -> None:
    """A duplicate replacing an omitted equal-length contributor must fail."""
    first, second = pair
    echoed = first + first

    assert echoed not in _all_interleavings(first, second), (
        f"the generator must produce an invalid sink for {first!r} and "
        f"{second!r}; got {echoed!r}"
    )
    assert not _is_interleaving(echoed, (first, second)), (
        f"a sink duplicating {first!r} and omitting {second!r} must be rejected "
        "even though its length matches the expected total"
    )
    assert _echo_problems(echoed, (first, second), wants=True) == _ECHO_MISMATCH, (
        "a same-length duplicate-and-omit sink must be reported by the witness"
    )
