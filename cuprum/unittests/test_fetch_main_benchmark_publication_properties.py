"""Property tests for the publication ownership decision.

`_classify_ownership` is the one pure decision that stands between a failed
publication and overwriting a file another writer now owns. These properties
generalise the named example table in
`test_fetch_main_benchmark_publication_rollback.py`: whatever the signature
values, rollback may restore only a destination it still owns.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from benchmarks._archive_publication import _classify_ownership
from benchmarks._archive_state import _FileSignature

# Signatures from a small integer pool so generated cases collide often
# enough to exercise the equality branches rather than always differing.
_signature = st.builds(
    _FileSignature,
    inode=st.integers(min_value=0, max_value=3),
    size=st.integers(min_value=0, max_value=3),
    mtime_ns=st.integers(min_value=0, max_value=3),
    mode=st.sampled_from([0o600, 0o640, 0o644]),
)
_optional_signature = st.none() | _signature


@settings(max_examples=200)
@given(
    current=_optional_signature,
    published=_optional_signature,
    previous=_optional_signature,
    has_backup=st.booleans(),
)
def test_owned_is_equivalent_to_matching_the_published_signature(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
    *,
    has_backup: bool,
) -> None:
    """`owned` means, and only means, that the published file is still there."""
    outcome = _classify_ownership(
        current,
        published,
        previous,
        has_backup=has_backup,
    )

    assert (outcome == "owned") == (current == published), (
        "ownership must track the published signature exactly; "
        f"current={current!r}, published={published!r}, "
        f"previous={previous!r}, has_backup={has_backup} gave {outcome!r}"
    )


@settings(max_examples=200)
@given(
    current=_optional_signature,
    published=_optional_signature,
    previous=_optional_signature,
    has_backup=st.booleans(),
)
def test_a_changed_signature_never_classifies_as_owned(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
    *,
    has_backup: bool,
) -> None:
    """A destination whose signature moved is never restored as this run's."""
    outcome = _classify_ownership(
        current,
        published,
        previous,
        has_backup=has_backup,
    )

    if current == published:
        return
    assert outcome != "owned", (
        "a destination that no longer matches the published signature must "
        f"not be restored; got {outcome!r} for current={current!r}, "
        f"published={published!r}, previous={previous!r}"
    )


@settings(max_examples=200)
@given(
    current=_optional_signature,
    published=_optional_signature,
    previous=_optional_signature,
)
def test_foreign_requires_a_backup_and_absences_without_one(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
) -> None:
    """Without an owned signature, a backup distinguishes foreign from absent."""
    with_backup = _classify_ownership(
        current,
        published,
        previous,
        has_backup=True,
    )
    without_backup = _classify_ownership(
        current,
        published,
        previous,
        has_backup=False,
    )

    if current in {published, previous}:
        assert with_backup == without_backup, (
            "the backup must not change an owned or unchanged classification; "
            f"current={current!r}, published={published!r}, previous={previous!r}"
        )
    else:
        assert (with_backup, without_backup) == ("foreign", "absent"), (
            "an unexplained destination is foreign when a backup is retained "
            f"and absent otherwise; got {with_backup!r}/{without_backup!r}"
        )
