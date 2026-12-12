"""Regression tests for bounded DEFLATE stream reading.

These cases pin the chunk-level output cap, the accept/reject boundary for
trailing compressed data, and the translation of zlib failures.
"""

from __future__ import annotations

import io
import typing as typ
import zipfile
import zlib

import pytest

from benchmarks._archive_limits import ExpansionBudget
from benchmarks._archive_stream import _MemberWrite, stream_member_to_disk
from benchmarks._artefact_archive import ArchiveLimits, extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    assert_extraction_rejected,
    deflate_boundary_archive,
    high_ratio_output_boundary_archive,
    invalid_deflate_archive,
    streamed_member_archive,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

if typ.TYPE_CHECKING:
    import pathlib as pth


def test_extract_accepts_a_stream_ending_at_the_chunk_boundary(
    tmp_path: pth.Path,
) -> None:
    """A DEFLATE stream ending exactly on the chunk boundary is accepted."""
    extracted = extract_artefact_archive(
        archive_bytes=deflate_boundary_archive(),
        output_dir=tmp_path / "output",
        limits=_limits(max_member_bytes=70_000, max_total_bytes=70_000),
    )

    assert [path.stat().st_size for path in extracted] == [65_531], (
        "the boundary-sized member should publish its declared bytes"
    )


@pytest.mark.parametrize(
    ("archive_bytes", "limits"),
    [
        pytest.param(
            deflate_boundary_archive(trailing_bytes=b"\x00"),
            _limits(max_member_bytes=70_000, max_total_bytes=70_000),
            id="chunk-boundary",
        ),
        pytest.param(
            high_ratio_output_boundary_archive(trailing_bytes=b"\x00"),
            _limits(max_member_bytes=128 * 1024, max_total_bytes=128 * 1024),
            id="high-ratio",
        ),
    ],
)
def test_extract_rejects_trailing_bytes_after_a_complete_stream(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    limits: ArchiveLimits,
) -> None:
    """Unread compressed bytes after a complete stream are rejected."""
    assert_extraction_rejected(
        tmp_path,
        archive_bytes,
        limits=limits,
        match="trailing",
        error=zipfile.BadZipFile,
    )


def test_extract_accepts_output_one_byte_over_the_chunk_boundary(
    tmp_path: pth.Path,
) -> None:
    """A member of 64 KiB plus one output byte is not truncated."""
    extracted = extract_artefact_archive(
        archive_bytes=high_ratio_output_boundary_archive(),
        output_dir=tmp_path / "output",
        limits=_limits(
            max_member_bytes=128 * 1024,
            max_total_bytes=128 * 1024,
        ),
    )

    assert [path.stat().st_size for path in extracted] == [64 * 1024 + 1], (
        "the member should publish all 64 KiB plus one output byte"
    )


def test_extract_rejects_invalid_deflate_data(tmp_path: pth.Path) -> None:
    """A zlib decoding failure is translated to BadZipFile."""
    assert_extraction_rejected(
        tmp_path,
        invalid_deflate_archive(),
        limits=_limits(),
        match="invalid DEFLATE data",
        error=zipfile.BadZipFile,
    )


def test_extract_caps_each_deflate_output_chunk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Each decompression call requests at most one stream chunk."""
    content = b"a" * (1024 * 1024)
    archive_bytes = _zip_bytes({"large.json": content})
    limits: list[int] = []
    real_decompressobj = zlib.decompressobj

    class _RecordingDecompressor:
        """Forward to zlib while recording each requested output cap."""

        def __init__(self) -> None:
            """Wrap a real decompressor for cap recording."""
            self._inner = real_decompressobj(-zlib.MAX_WBITS)

        def __getattr__(self, name: str) -> object:
            """Forward attribute reads to the real decompressor."""
            return getattr(self._inner, name)

        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            """Record the cap and decompress the supplied chunk."""
            limits.append(max_length)
            return self._inner.decompress(data, max_length)

    monkeypatch.setattr(
        "benchmarks._archive_stream._new_decompressor",
        lambda *_args: _RecordingDecompressor(),
    )

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=tmp_path / "output",
        limits=_limits(
            max_member_bytes=2 * 1024 * 1024,
            max_total_bytes=2 * 1024 * 1024,
        ),
    )

    assert [path.stat().st_size for path in extracted] == [len(content)], (
        "the high-ratio member should publish its declared bytes"
    )
    assert limits, "the decompressor should have been called"
    assert all(0 < limit <= 64 * 1024 for limit in limits), (
        "each decompression call must request between 1 byte and one 64 KiB chunk"
    )


def test_extract_accepts_a_streamed_member_with_a_data_descriptor(
    tmp_path: pth.Path,
) -> None:
    """A member written with a data descriptor extracts normally."""
    extracted = extract_artefact_archive(
        archive_bytes=streamed_member_archive(),
        output_dir=tmp_path / "output",
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["streamed.json"], (
        "the streamed member should be published"
    )
    assert extracted[0].read_bytes() == b'{"streamed": true}', (
        "the streamed member should hold the archived bytes"
    )


class _PartialSink:
    """Accept one byte per write and collect the rest."""

    def __init__(self) -> None:
        """Initialize an empty received-data buffer."""
        self.data = bytearray()

    def write(self, chunk: bytes) -> int:
        """Accept one byte and report the count."""
        accepted = min(1, len(chunk))
        self.data.extend(chunk[:accepted])
        return accepted


class _StalledSink:
    """Refuse every write."""

    def write(self, _chunk: bytes) -> int:
        """Report that no data was accepted."""
        return 0


def _member_for(payload: bytes) -> zipfile.ZipInfo:
    """Return a member record describing *payload*."""
    member = zipfile.ZipInfo("member.json")
    member.file_size = len(payload)
    member.CRC = zlib.crc32(payload)
    return member


def test_member_write_loops_on_short_sink_writes() -> None:
    """A sink that accepts partial chunks still receives the whole member."""
    payload = b"abcd"
    sink = _PartialSink()
    write = _MemberWrite(
        member=_member_for(payload),
        sink=sink,
        budget=ExpansionBudget(limits=_limits()),
    )

    write.write(payload)
    write.finish()

    assert bytes(sink.data) == payload, "every byte of the chunk should reach the sink"


def test_member_write_rejects_a_stalled_sink() -> None:
    """A sink that accepts no data rejects the member."""
    write = _MemberWrite(
        member=_member_for(b"a"),
        sink=_StalledSink(),
        budget=ExpansionBudget(limits=_limits()),
    )

    with pytest.raises(zipfile.BadZipFile, match="accepted no data"):
        write.write(b"a")


def test_stream_member_to_disk_charges_observed_bytes() -> None:
    """A streamed member is rejected once the archive budget is spent."""
    payload = b"a" * 70_000
    sink = io.BytesIO()
    budget = ExpansionBudget(
        limits=_limits(max_member_bytes=1_000_000, max_total_bytes=70_000),
        total_bytes=10,
    )

    with pytest.raises(ValueError, match="expanded size exceeds 70000 bytes"):
        stream_member_to_disk(memoryview(payload), _member_for(payload), sink, budget)

    assert len(sink.getvalue()) == 64 * 1024, (
        "only chunks accepted before the overrun may reach the sink"
    )
    assert budget.total_bytes == 64 * 1024 + 10, (
        "accepted bytes must be charged to the archive budget"
    )


def test_stream_member_to_disk_rejects_a_member_above_its_own_ceiling() -> None:
    """The streamed charge rejects a member declared over its own ceiling."""
    payload = b"abcd"
    budget = ExpansionBudget(limits=_limits(max_member_bytes=2, max_total_bytes=100))

    with pytest.raises(ValueError, match="exceeds 2 expanded bytes"):
        stream_member_to_disk(
            memoryview(payload),
            _member_for(payload),
            io.BytesIO(),
            budget,
        )

    assert budget.total_bytes == 0, (
        "a rejected member charge must not advance the archive budget"
    )
