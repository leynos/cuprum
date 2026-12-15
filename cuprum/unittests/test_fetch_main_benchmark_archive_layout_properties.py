"""Property coverage for the lexical archive-member layout policy.

:func:`benchmarks.plan_member_paths` is an invariant over an unbounded space of
raw member names. These properties pin the three decisions that make the policy
safe: an accepted plan names each destination exactly once under a
case-insensitive fold, two members that differ only by case or by their
file-versus-directory role are rejected, and a rejected plan never escapes the
output root.
"""

from __future__ import annotations

import operator
import string
import unicodedata

import pytest
from hypothesis import assume, given, reject, settings
from hypothesis import strategies as st

from benchmarks import _archive_layout
from benchmarks._archive_layout import MemberPath, plan_member_paths

_SAFE_ALPHABET = string.ascii_letters + string.digits + "_-"
#: Separators and spellings the policy must either normalize or reject.
_HOSTILE_FRAGMENTS = [
    "..",
    ".",
    "",
    "/",
    "\\",
    "\x00",
    ":",
    "name.",
    "name ",
    "A",
    "a",
    "\u00c9",  # LATIN CAPITAL LETTER E WITH ACUTE (precomposed)
    "\u00e9",  # LATIN SMALL LETTER E WITH ACUTE (precomposed)
    "e\u0301",  # e + COMBINING ACUTE ACCENT (decomposed)
]


def _component() -> st.SearchStrategy[str]:
    """Generate one ordinary path component of bounded length."""
    return st.text(alphabet=_SAFE_ALPHABET, min_size=1, max_size=6)


def _raw_name() -> st.SearchStrategy[str]:
    """Generate a raw member name that may contain a hostile fragment."""
    plain = st.lists(_component(), min_size=0, max_size=3).map("/".join)
    hostile = st.lists(
        st.one_of(_component(), st.sampled_from(_HOSTILE_FRAGMENTS)),
        min_size=1,
        max_size=3,
    ).map("/".join)
    return st.one_of(plain, hostile)


def _plan_outcome(
    names: list[str],
) -> tuple[tuple[MemberPath, ...] | None, ValueError | None]:
    """Return the planned members, or the rejection that prevented them."""
    try:
        return plan_member_paths(names), None
    except ValueError as error:
        return None, error


def _folded(parts: tuple[str, ...]) -> tuple[str, ...]:
    """Return the case-insensitive identity of a planned path."""
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)


def _case_variant(name: str) -> str:
    """Return a spelling of *name* whose case differs on at least one part."""
    head, _, tail = name.rpartition("/")
    swapped = tail.swapcase()
    if swapped == tail:
        swapped = tail.upper() if tail.upper() != tail else tail.lower()
    return f"{head}/{swapped}" if head else swapped


@st.composite
def _accepted_plans(
    draw: st.DrawFn,
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Draw member names and keep only the archive layouts the policy accepts."""
    names = draw(st.lists(_raw_name(), min_size=1, max_size=4))
    try:
        planned = plan_member_paths(names)
    except ValueError:
        reject()
    return tuple(names), tuple(member.parts for member in planned)


@given(plan=_accepted_plans())
@settings(max_examples=150, deadline=None)
def test_accepted_plans_name_each_destination_once(
    plan: tuple[tuple[str, ...], tuple[tuple[str, ...], ...]],
) -> None:
    """An accepted archive has no folded duplicate among its file members."""
    names, parts = plan
    file_paths = [
        member_parts
        for name, member_parts in zip(names, parts, strict=True)
        if not name.endswith("/")
    ]
    folded = [_folded(member_parts) for member_parts in file_paths]
    assert len(set(folded)) == len(folded), (
        "an accepted plan must not name two destinations with one folded key"
    )


@given(plan=_accepted_plans())
@settings(max_examples=100, deadline=None)
def test_a_case_variant_of_an_accepted_file_is_rejected(
    plan: tuple[tuple[str, ...], tuple[tuple[str, ...], ...]],
) -> None:
    """Adding a case variant of an accepted file member is always rejected."""
    names, _ = plan
    files = [name for name in names if not name.endswith("/")]
    assume(bool(files))
    original = files[0]
    variant = _case_variant(original)
    assume(variant != original)
    with pytest.raises(ValueError, match="collides with an earlier member"):
        plan_member_paths((*names, variant))


def _directory_and_file_names() -> st.SearchStrategy[tuple[str, str]]:
    """Generate a directory spelling and a file spelling that claim it."""
    # Every component starts with an ordinary letter and never matches a
    # Windows device stem such as ``CON``, which has its own tests.
    component = st.builds(
        operator.add,
        st.sampled_from(string.ascii_lowercase),
        st.text(alphabet=_SAFE_ALPHABET, min_size=0, max_size=5),
    ).filter(lambda part: not _archive_layout._is_windows_device_component(part))
    return st.tuples(
        st.lists(component, min_size=1, max_size=2).map("/".join),
        component,
    )


@given(
    target=_directory_and_file_names(),
    reverse=st.booleans(),
)
@settings(max_examples=100, deadline=None)
def test_a_file_and_directory_claiming_one_path_are_always_rejected(
    target: tuple[str, str],
    reverse: bool,
) -> None:
    """A file member and a directory record cannot name the same path."""
    directory, leaf = target
    claimed = f"{directory}/{leaf}"
    members = [(f"{claimed}/",), (claimed,)]
    if reverse:
        members.reverse()
    with pytest.raises(ValueError, match="collides with an earlier member"):
        plan_member_paths(member[0] for member in members)


@given(names=st.lists(_raw_name(), min_size=1, max_size=4))
@settings(max_examples=200, deadline=None)
def test_accepted_plans_never_escape_the_output_root(names: list[str]) -> None:
    """Every accepted plan stays inside the output root."""
    planned, error = _plan_outcome(names)
    if error is not None or planned is None:
        return
    for member in planned:
        assert not any(part in {"..", ""} for part in member.parts), (
            "an accepted path must not keep a traversal or empty component"
        )
        assert not member.parts or not member.parts[0].startswith(("/", "\\")), (
            "an accepted path must not be absolute"
        )
        assert "\x00" not in member.archive_name, (
            "an accepted path must not carry a NUL byte"
        )


def test_an_empty_archive_plans_no_members() -> None:
    """An empty archive is accepted with no planned members."""
    assert plan_member_paths([]) == (), "an empty archive has no members"


@given(names=st.lists(_raw_name(), min_size=1, max_size=4))
@settings(max_examples=200, deadline=None)
def test_a_rejection_quotes_a_member_from_the_input(names: list[str]) -> None:
    """Any rejection quotes one of the input members."""
    planned, error = _plan_outcome(names)
    if error is None and planned is not None:
        assert len(planned) == len(names), (
            "a validated plan must describe exactly the members it was given"
        )
        return
    # The rejection is rendered with ``repr``, so a NUL or a backslash appears
    # escaped rather than raw. A member of the input is not necessarily the
    # name quoted: a directory collision reports the earlier member, and a
    # duplicate reports the pair, so assert the quoted name is one of them.
    quoted = [repr(name) for name in names]
    assert any(name in str(error) for name in quoted), (
        "a rejection must quote the member that caused it"
    )
