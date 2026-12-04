"""Regression tests for bounded DEFLATE stream reading.

These cases pin the chunk-level output cap, the accept/reject boundary for
trailing compressed data, and the translation of zlib failures.
"""

from __future__ import annotations

import typing as typ
import zipfile
import zlib

import pytest

from benchmarks._archive_limits import ExpansionBudget
from benchmarks._archive_stream import _MemberWrite
from benchmarks._artefact_archive import ArchiveLimits, extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    _member_data_start,
    assert_extraction_rejected,
    deflate_boundary_archive,
    high_ratio_output_boundary_archive,
    invalid_deflate_archive,
    streamed_member_archive,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

if typ.TYPE_CHECKING:
    import collections.abc as cabc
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


def _central_and_local(archive_bytes: bytearray) -> tuple[int, int]:
    """Return the first central record and its local header offsets."""
    central = archive_bytes.find(b"PK\x01\x02")
    assert central >= 0, "fixture should contain a central directory record"
    local = int.from_bytes(archive_bytes[central + 42 : central + 46], "little")
    return central, local


def _set_data_descriptor_flag(archive_bytes: bytearray) -> None:
    """Declare a data descriptor without adding one."""
    central, local = _central_and_local(archive_bytes)
    for offset in (central + 8, local + 6):
        flags = int.from_bytes(archive_bytes[offset : offset + 2], "little")
        archive_bytes[offset : offset + 2] = (flags | 0x8).to_bytes(2, "little")


def _mismatch_local_crc(archive_bytes: bytearray) -> None:
    """Change the local CRC without touching the central record."""
    _, local = _central_and_local(archive_bytes)
    archive_bytes[local + 14 : local + 18] = (0).to_bytes(4, "little")


def _data_descriptor_offset(archive_bytes: bytearray) -> int:
    """Return the offset where the first member's descriptor should start."""
    central, local = _central_and_local(archive_bytes)
    name_length = int.from_bytes(archive_bytes[local + 26 : local + 28], "little")
    extra_length = int.from_bytes(archive_bytes[local + 28 : local + 30], "little")
    compressed = int.from_bytes(archive_bytes[central + 20 : central + 24], "little")
    return local + 30 + name_length + extra_length + compressed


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


def _member_archive() -> bytes:
    """Return a single-member archive with an ordinary payload."""
    return _zip_bytes({"member.json": b"a" * 64})


def _directory_archive(content: bytes) -> bytes:
    """Return a two-member archive whose first entry is a directory."""
    return _zip_bytes({"dir/": content, "file.json": b"{}"})


def _point_member_at_a_comment_signature(archive_bytes: bytearray) -> None:
    """Point the central record at a local signature inside the EOCD comment."""
    central, _ = _central_and_local(archive_bytes)
    eocd = archive_bytes.rfind(b"PK\x05\x06")
    comment_length = int.from_bytes(archive_bytes[eocd + 20 : eocd + 22], "little")
    archive_bytes[eocd + 20 : eocd + 22] = (comment_length + 4).to_bytes(2, "little")
    archive_bytes.extend(b"PK\x03\x04")
    header_offset = len(archive_bytes) - 4
    archive_bytes[central + 42 : central + 46] = header_offset.to_bytes(4, "little")


def _set_local_descriptor_flag(archive_bytes: bytearray) -> None:
    """Set the data-descriptor flag in the local header only."""
    _, local = _central_and_local(archive_bytes)
    flags = int.from_bytes(archive_bytes[local + 6 : local + 8], "little")
    archive_bytes[local + 6 : local + 8] = (flags | 0x8).to_bytes(2, "little")


def _corrupt_directory_signature(archive_bytes: bytearray) -> None:
    """Replace the directory member's local signature."""
    _, local = _central_and_local(archive_bytes)
    archive_bytes[local : local + 4] = b"BAD!"


def _corrupt_directory_payload(archive_bytes: bytearray) -> None:
    """Flip the first byte of the directory member's compressed data."""
    _, local = _central_and_local(archive_bytes)
    archive_bytes[_member_data_start(archive_bytes, local)] ^= 0xFF


@pytest.mark.parametrize(
    ("archive_bytes", "mutate", "match"),
    [
        pytest.param(
            _member_archive(),
            _set_data_descriptor_flag,
            "no data descriptor",
            id="missing-descriptor",
        ),
        pytest.param(
            _member_archive(),
            _mismatch_local_crc,
            "mismatched local CRC or sizes",
            id="local-crc",
        ),
        pytest.param(
            _member_archive(),
            _point_member_at_a_comment_signature,
            "truncated local header",
            id="truncated-local-header",
        ),
        pytest.param(
            _member_archive(),
            _set_local_descriptor_flag,
            "mismatched data-descriptor flags",
            id="descriptor-flag-mismatch",
        ),
        pytest.param(
            _directory_archive(b""),
            _corrupt_directory_signature,
            "malformed local header",
            id="directory-header",
        ),
        pytest.param(
            _directory_archive(b"x"),
            _corrupt_directory_payload,
            "bad CRC|invalid DEFLATE data|truncated or trailing",
            id="directory-payload",
        ),
    ],
)
def test_extract_rejects_inconsistent_member_metadata(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    mutate: cabc.Callable[[bytearray], None],
    match: str,
) -> None:
    """Inconsistent member metadata is rejected before publication."""
    mutable = bytearray(archive_bytes)
    mutate(mutable)

    assert_extraction_rejected(
        tmp_path,
        bytes(mutable),
        limits=_limits(),
        match=match,
        error=zipfile.BadZipFile,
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
