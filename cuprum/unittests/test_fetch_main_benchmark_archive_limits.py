"""Regression tests for bounded benchmark artefact extraction.

The HTTP download cap bounds compressed bytes only. These tests pin the
expanded-size policy: declared and observed per-member limits, an aggregate
limit across members, a member-count limit, and cleanup of partial outputs.
"""

from __future__ import annotations

import errno
import typing as typ
import zipfile

import pytest

from benchmarks._artefact_archive import ArchiveLimits, extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    _PreflightRejection,
    assert_extraction_rejected,
    assert_rejected_before_zip,
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def test_extract_rejects_member_declaring_more_than_member_budget(
    tmp_path: pth.Path,
) -> None:
    """A member whose declared expansion exceeds its ceiling is rejected."""
    assert_extraction_rejected(
        tmp_path,
        _zip_bytes({"baseline.json": b"a" * 4096}),
        limits=ArchiveLimits(
            max_member_bytes=1024,
            max_total_bytes=1 << 20,
            max_members=10,
        ),
        match="exceeding the limit of 1024",
    )


def test_extract_rejects_declared_total_above_archive_budget(
    tmp_path: pth.Path,
) -> None:
    """Members individually under budget are rejected once they sum over it."""
    assert_extraction_rejected(
        tmp_path,
        _zip_bytes({
            "first.json": b"a" * 800,
            "second.json": b"b" * 800,
        }),
        limits=ArchiveLimits(
            max_member_bytes=1024,
            max_total_bytes=1200,
            max_members=10,
        ),
        match="exceeding the limit of 1200",
    )


def test_extract_counts_directory_entries_in_the_declared_size(
    tmp_path: pth.Path,
) -> None:
    """A directory entry's declared size counts against the member ceiling."""
    archive_bytes = bytearray(_zip_bytes({"dir/": b"", "file.json": b"{}"}))
    central = archive_bytes.find(b"PK\x01\x02")
    assert central >= 0, "fixture should contain a central directory record"
    name_start = central + 46
    assert bytes(archive_bytes[name_start : name_start + 4]) == b"dir/", (
        "fixture should list the directory entry first"
    )
    archive_bytes[central + 24 : central + 28] = (2048).to_bytes(4, "little")

    assert_extraction_rejected(
        tmp_path,
        bytes(archive_bytes),
        limits=_limits(max_member_bytes=1024, max_total_bytes=4096),
        match="exceeding the limit of 1024",
    )


def test_extract_rejects_excess_members_before_constructing_the_zip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The entry-count ceiling applies before ZipFile allocates members."""
    assert_rejected_before_zip(
        monkeypatch,
        tmp_path,
        case=_PreflightRejection(
            archive_bytes=_zip_bytes({
                f"part-{index}.json": b"{}" for index in range(3)
            }),
            limits=_limits(max_total_bytes=1024, max_members=2),
            match="exceeding the limit of 2",
        ),
    )


def test_extract_rejects_high_ratio_member_before_decompression(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A small archive expanding far beyond its budget fails on the declaration."""
    archive_bytes = _zip_bytes({"bomb.json": b"a" * (1024 * 1024)})
    assert len(archive_bytes) < 4096, "fixture should stay a small archive"

    def fail_stream(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Fail if extraction starts streaming before the size check."""
        msg = "declared-size rejection must precede streaming"
        raise AssertionError(msg)

    monkeypatch.setattr(
        "benchmarks._artefact_archive.stream_member_to_disk",
        fail_stream,
    )
    output_dir = tmp_path / "output"

    with pytest.raises(ValueError, match="exceeding the limit of 4096"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=ArchiveLimits(
                max_member_bytes=4096,
                max_total_bytes=1 << 20,
                max_members=10,
            ),
        )

    assert not published_names(output_dir), "no output should be written"


@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA],
    ids=["bzip2", "lzma"],
)
def test_extract_rejects_compression_without_a_bounded_read(
    tmp_path: pth.Path,
    compression: int,
) -> None:
    """Methods that can decompress unbounded output are rejected up front."""
    assert_extraction_rejected(
        tmp_path,
        _zip_bytes(
            {"compressed.json": b"a" * 4096},
            compression=compression,
        ),
        limits=ArchiveLimits(
            max_member_bytes=1024 * 1024,
            max_total_bytes=1024 * 1024,
            max_members=10,
        ),
        match="unsupported compression method",
    )


def test_extract_removes_partial_outputs_after_a_write_failure(
    tmp_path: pth.Path,
) -> None:
    """A member colliding with an existing directory fails and cleans up."""
    archive_bytes = _zip_bytes({
        "nested": b"not-a-directory",
        "nested/child.json": b'{"child": true}',
    })
    output_dir = tmp_path / "output"

    with pytest.raises(FileExistsError) as excinfo:
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=ArchiveLimits(
                max_member_bytes=1024,
                max_total_bytes=4096,
                max_members=10,
            ),
        )

    assert excinfo.value.errno == errno.EEXIST, (
        "the staging path must collide with the earlier file member"
    )

    assert not published_names(output_dir), (
        "cleanup must remove the written child and the blocking directory"
    )


def test_extract_accepts_a_multi_chunk_member_within_both_budgets(
    tmp_path: pth.Path,
) -> None:
    """A member read over many chunks is charged once per chunk."""
    member_bytes = bytes(range(256)) * 4096
    archive_bytes = _zip_bytes({"large-baseline.json": member_bytes})
    output_dir = tmp_path / "output"

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=ArchiveLimits(
            max_member_bytes=2 * 1024 * 1024,
            max_total_bytes=len(member_bytes),
            max_members=10,
        ),
    )

    assert [path.name for path in extracted] == ["large-baseline.json"], (
        "the multi-chunk member should extract"
    )
    assert extracted[0].stat().st_size == len(member_bytes), (
        "the whole member should reach disk"
    )
    assert extracted[0].read_bytes() == member_bytes, (
        "every chunk should reach disk with its own contents"
    )


def test_extract_writes_ordinary_baseline_artefacts_within_budgets(
    tmp_path: pth.Path,
) -> None:
    """Ordinary nested baseline artefacts extract when every budget is met."""
    archive_bytes = _zip_bytes({
        "main-plan.json": b'{"dry_run": true}',
        "nested/main-throughput.json": b'{"results": []}',
    })
    output_dir = tmp_path / "output"

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=ArchiveLimits(
            max_member_bytes=1024,
            max_total_bytes=4096,
            max_members=10,
        ),
    )

    assert [path.name for path in extracted] == [
        "main-plan.json",
        "main-throughput.json",
    ], "extraction should report the written baseline files"
    assert extracted[1].read_bytes() == b'{"results": []}', (
        "the nested baseline file should hold the archived bytes"
    )


def test_staging_cleanup_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A staging removal failure after publication is reported."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()

    def fail_rmtree(*_args: object, **_kwargs: object) -> None:
        """Fail the staging cleanup."""
        msg = "busy"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._artefact_archive._remove_staging_directory",
        fail_rmtree,
    )

    with pytest.raises(OSError, match="busy"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert (output_dir / "baseline.json").exists(), (
        "publication should have completed before cleanup failed"
    )


def test_staging_cleanup_failure_preserves_the_extraction_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A cleanup failure after rejected extraction reports both failures."""
    output_dir = tmp_path / "output"

    def fail_rmtree(*_args: object, **_kwargs: object) -> None:
        """Fail the staging cleanup."""
        msg = "busy"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._artefact_archive._remove_staging_directory",
        fail_rmtree,
    )

    with pytest.raises(OSError, match="busy") as excinfo:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"../escape.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert isinstance(excinfo.value.__cause__, ValueError), (
        "the cleanup failure must preserve the extraction error as its cause"
    )
    assert "archive member path" in str(excinfo.value.__cause__), (
        "the preserved cause should identify the rejected member path"
    )
