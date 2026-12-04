"""Property coverage for benchmark artefact extraction budgets.

The per-member, aggregate, and member-count ceilings are invariants over sizes,
orderings, and entry counts. These properties pin the exact ceiling and the
first value above it, and check that rejection publishes nothing.
"""

from __future__ import annotations

import pathlib as pth
import tempfile
import typing as typ

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from benchmarks._artefact_archive import ArchiveLimits, extract_artefact_archive
from cuprum.unittests._artefact_archive_support import archive_limits, zip_bytes

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _assert_budget_outcome(
    archive_bytes: bytes,
    *,
    limits: ArchiveLimits,
    accepted: bool,
    match: str,
    expected_sizes: cabc.Sequence[int],
) -> None:
    """Assert the extraction decision for one generated archive."""
    with tempfile.TemporaryDirectory() as tmp:
        output_dir = pth.Path(tmp) / "output"
        if accepted:
            extracted = extract_artefact_archive(
                archive_bytes=archive_bytes,
                output_dir=output_dir,
                limits=limits,
            )
            assert [path.stat().st_size for path in extracted] == list(
                expected_sizes
            ), "accepted members must publish their declared bytes"
            return
        with pytest.raises(ValueError, match=match):
            extract_artefact_archive(
                archive_bytes=archive_bytes,
                output_dir=output_dir,
                limits=limits,
            )
        assert not output_dir.exists() or not list(output_dir.iterdir()), (
            "rejection must publish nothing"
        )


@given(
    member_size=st.integers(min_value=0, max_value=4096),
    limit=st.integers(min_value=0, max_value=4096),
)
@settings(max_examples=30, deadline=None)
@example(member_size=0, limit=0)
@example(member_size=1, limit=0)
@example(member_size=1024, limit=1024)
@example(member_size=1025, limit=1024)
def test_member_budget_property(member_size: int, limit: int) -> None:
    """Extraction accepts a member up to its ceiling and rejects one above it."""
    _assert_budget_outcome(
        zip_bytes({"member.json": b"a" * member_size}),
        limits=archive_limits(max_member_bytes=limit, max_total_bytes=1 << 20),
        accepted=member_size <= limit,
        match="expanded",
        expected_sizes=[member_size],
    )


@given(
    first=st.integers(min_value=0, max_value=2048),
    second=st.integers(min_value=0, max_value=2048),
    total=st.integers(min_value=0, max_value=4096),
    reverse=st.booleans(),
)
@settings(max_examples=30, deadline=None)
@example(first=0, second=0, total=0, reverse=False)
@example(first=1, second=0, total=0, reverse=False)
@example(first=1, second=1, total=2, reverse=False)
@example(first=1, second=1, total=2, reverse=True)
@example(first=1, second=1, total=1, reverse=False)
@example(first=1, second=1, total=1, reverse=True)
def test_aggregate_budget_property(
    first: int,
    second: int,
    total: int,
    reverse: bool,
) -> None:
    """The aggregate ceiling holds across member orderings."""
    members = [("first.json", b"a" * first), ("second.json", b"b" * second)]
    if reverse:
        members.reverse()
    _assert_budget_outcome(
        zip_bytes(dict(members)),
        limits=archive_limits(max_member_bytes=2048, max_total_bytes=total),
        accepted=first + second <= total,
        match="expanded",
        expected_sizes=[len(content) for _, content in members],
    )


@given(
    count=st.integers(min_value=0, max_value=5),
    limit=st.integers(min_value=0, max_value=5),
)
@settings(max_examples=20, deadline=None)
@example(count=0, limit=0)
@example(count=1, limit=0)
@example(count=1, limit=1)
@example(count=2, limit=1)
def test_member_count_budget_property(count: int, limit: int) -> None:
    """The member-count ceiling accepts exactly the allowed entries."""
    _assert_budget_outcome(
        zip_bytes({f"part-{index}.json": b"{}" for index in range(count)}),
        limits=archive_limits(max_members=limit),
        accepted=count <= limit,
        match="exceeding the limit",
        expected_sizes=[len(b"{}")] * count,
    )


@given(position=st.integers(min_value=0, max_value=3), reverse=st.booleans())
@settings(max_examples=16, deadline=None)
def test_failed_archive_preserves_existing_outputs_property(
    position: int,
    reverse: bool,
) -> None:
    """A generated failing member position never publishes staged output."""
    members = [(f"part-{index}.json", b"{}") for index in range(3)]
    members.insert(position, ("../escape.json", b"{}"))
    if reverse:
        members.reverse()
    archive_bytes = zip_bytes(dict(members))
    with tempfile.TemporaryDirectory() as tmp:
        output_dir = pth.Path(tmp) / "output"
        output_dir.mkdir()
        existing = output_dir / "part-0.json"
        existing.write_text("keep", encoding="utf-8")

        with pytest.raises(ValueError, match="archive member path"):
            extract_artefact_archive(
                archive_bytes=archive_bytes,
                output_dir=output_dir,
                limits=archive_limits(),
            )

        assert not (output_dir.parent / "escape.json").exists(), (
            "a rejected traversal member must not write outside the output"
        )
        assert existing.read_text(encoding="utf-8") == "keep", (
            "a failed archive must leave the existing content unchanged"
        )
        assert [path.name for path in output_dir.iterdir()] == ["part-0.json"], (
            "staging must be removed and existing outputs preserved"
        )
