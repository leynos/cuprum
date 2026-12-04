"""Regression tests for bounded benchmark artefact extraction.

The HTTP download cap bounds compressed bytes only. These tests pin the
expanded-size policy: declared and observed per-member limits, an aggregate
limit across members, a member-count limit, and cleanup of partial outputs.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ
import zipfile

import pytest

from benchmarks._artefact_archive import ArchiveLimits, extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import assert_extraction_rejected
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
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


def test_extract_rejects_archive_with_too_many_members(
    tmp_path: pth.Path,
) -> None:
    """An archive declaring more entries than the ceiling is rejected."""
    archive_bytes = _zip_bytes({f"part-{index}.json": b"{}" for index in range(3)})

    with pytest.raises(ValueError, match="exceeding the limit of 2"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=tmp_path / "output",
            limits=ArchiveLimits(
                max_member_bytes=1024,
                max_total_bytes=1024,
                max_members=2,
            ),
        )


@dc.dataclass(frozen=True, slots=True)
class _PreflightRejection:
    """Describe an archive the preflight must reject before ZipFile."""

    archive_bytes: bytes
    limits: ArchiveLimits
    match: str
    error: type[Exception] = ValueError


def _assert_rejected_before_zip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    case: _PreflightRejection,
) -> None:
    """Assert the preflight rejects the archive before ZipFile is built."""

    def fail_zip(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Fail if ZipFile is constructed before the preflight rejects."""
        msg = "the preflight rejection must precede ZipFile construction"
        raise AssertionError(msg)

    monkeypatch.setattr("benchmarks._artefact_archive._open_zip", fail_zip)
    with pytest.raises(case.error, match=case.match):
        extract_artefact_archive(
            archive_bytes=case.archive_bytes,
            output_dir=tmp_path / "output",
            limits=case.limits,
        )


def test_extract_rejects_excess_members_before_constructing_the_zip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The entry-count ceiling applies before ZipFile allocates members."""
    _assert_rejected_before_zip(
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


def _set_zip64_sentinels(archive_bytes: bytearray) -> None:
    """Set the conventional end-record directory fields to their sentinels."""
    eocd_offset = archive_bytes.rfind(b"PK\x05\x06")
    assert eocd_offset >= 0, "fixture should contain an end record"
    archive_bytes[eocd_offset + 16 : eocd_offset + 20] = b"\xff\xff\xff\xff"


def _set_zip64_locator(archive_bytes: bytearray) -> None:
    """Plant a ZIP64 locator pointing at a ZIP64 end record."""
    eocd_offset = archive_bytes.rfind(b"PK\x05\x06")
    assert eocd_offset >= 20, "fixture should carry a trailing end record"
    central = archive_bytes.find(b"PK\x01\x02")
    assert central >= 0, "fixture should contain a central directory record"
    archive_bytes[central : central + 4] = b"PK\x06\x06"
    locator = eocd_offset - 20
    archive_bytes[locator : locator + 4] = b"PK\x06\x07"
    archive_bytes[locator + 8 : locator + 16] = central.to_bytes(8, "little")


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_set_zip64_sentinels, id="sentinel-fields"),
        pytest.param(_set_zip64_locator, id="locator-with-zero-fields"),
    ],
)
def test_extract_rejects_zip64_layouts_before_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    mutate: cabc.Callable[[bytearray], None],
) -> None:
    """A ZIP64 layout is rejected before the reader parses it."""
    archive_bytes = bytearray(_zip_bytes({"baseline.json": b"{}"}))
    mutate(archive_bytes)

    _assert_rejected_before_zip(
        monkeypatch,
        tmp_path,
        case=_PreflightRejection(
            archive_bytes=bytes(archive_bytes),
            limits=_limits(),
            match="ZIP64 archives are not supported",
        ),
    )


def test_extract_rejects_ambiguous_end_records_before_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A later, inconsistent end record is rejected rather than skipped."""
    archive_bytes = _zip_bytes({"baseline.json": b"{}"}) + (
        b"PK\x05\x06" + b"\x00" * 18 + b"\xff\xff"
    )

    _assert_rejected_before_zip(
        monkeypatch,
        tmp_path,
        case=_PreflightRejection(
            archive_bytes=archive_bytes,
            limits=_limits(),
            match="ambiguous",
            error=zipfile.BadZipFile,
        ),
    )


def test_extract_rejects_structurally_invalid_zip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A structurally invalid archive raises the documented BadZipFile."""
    _assert_rejected_before_zip(
        monkeypatch,
        tmp_path,
        case=_PreflightRejection(
            archive_bytes=b"not a zip archive",
            limits=_limits(),
            match="end-of-central-directory",
            error=zipfile.BadZipFile,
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

    assert not list(output_dir.iterdir()), "no output should be written"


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

    with pytest.raises(ValueError, match="collides with an earlier member"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=ArchiveLimits(
                max_member_bytes=1024,
                max_total_bytes=4096,
                max_members=10,
            ),
        )

    assert not list(output_dir.iterdir()), (
        "cleanup must remove the written child and the blocking directory"
    )


def test_extract_accepts_a_multi_chunk_member_within_both_budgets(
    tmp_path: pth.Path,
) -> None:
    """A member read over many chunks is charged once per chunk."""
    member_bytes = b"a" * (1024 * 1024)
    archive_bytes = _zip_bytes({"large-baseline.json": member_bytes})
    output_dir = tmp_path / "output"

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=ArchiveLimits(
            max_member_bytes=2 * 1024 * 1024,
            max_total_bytes=4 * 1024 * 1024,
            max_members=10,
        ),
    )

    assert [path.name for path in extracted] == ["large-baseline.json"], (
        "the multi-chunk member should extract"
    )
    assert extracted[0].stat().st_size == len(member_bytes), (
        "the whole member should reach disk"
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
