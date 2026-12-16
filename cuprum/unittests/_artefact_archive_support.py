"""Shared archive fixtures for benchmark artefact extraction tests."""

from __future__ import annotations

import dataclasses as dc
import io
import json
import pathlib as pth
import struct
import typing as typ
import warnings
import zipfile
import zlib

import pytest

from benchmarks._artefact_archive import ArchiveLimits, extract_artefact_archive
from benchmarks._artefact_lock import LOCK_FILENAME

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _retained_backup(staging_dir: pth.Path) -> tuple[pth.Path, str]:
    """Return the retained backup path and its recorded destination."""
    manifest = json.loads(
        (staging_dir / "backup" / "manifest.json").read_text(encoding="utf-8")
    )
    ((backup, destination),) = manifest.items()
    return pth.Path(backup), destination


@dc.dataclass(frozen=True, slots=True)
class _PreflightRejection:
    """Describe an archive the preflight must reject before ZipFile."""

    archive_bytes: bytes
    limits: ArchiveLimits
    match: str
    error: type[Exception] = ValueError


def assert_rejected_before_zip(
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


def _local_header_offset(archive_bytes: bytes | bytearray, central: int) -> int:
    """Return the local-header offset declared by a central record."""
    return int.from_bytes(archive_bytes[central + 42 : central + 46], "little")


def _member_data_start(archive_bytes: bytes | bytearray, local: int) -> int:
    """Return the offset where a member's file data begins."""
    name_length = int.from_bytes(archive_bytes[local + 26 : local + 28], "little")
    extra_length = int.from_bytes(archive_bytes[local + 28 : local + 30], "little")
    return local + 30 + name_length + extra_length


def zip_bytes(
    members: cabc.Mapping[str, bytes],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """Build an in-memory ZIP archive from member contents.

    Parameters
    ----------
    members : collections.abc.Mapping[str, bytes]
        Member names mapped to their uncompressed contents, written in order.
    compression : int
        ``zipfile`` compression method applied to every member.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer,
        mode="w",
        compression=compression,
    ) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def ordered_zip_bytes(
    members: cabc.Iterable[tuple[str, bytes]],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """Build an in-memory ZIP from ordered records, preserving duplicates.

    A mapping would collapse two records that share a name, which is exactly
    the archive shape the collision policy must reject.

    Parameters
    ----------
    members : collections.abc.Iterable[tuple[str, bytes]]
        Member names and contents in the order they should be recorded.
    compression : int
        ``zipfile`` compression method applied to every member.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.
    """
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        # ``writestr`` warns about the duplicate names this helper must emit.
        warnings.filterwarnings("ignore", message="Duplicate name")
        with zipfile.ZipFile(
            buffer,
            mode="w",
            compression=compression,
        ) as archive:
            for name, content in members:
                archive.writestr(name, content)
    return buffer.getvalue()


def zip_with_raw_name(*, raw_name: bytes, content: bytes = b"{}") -> bytes:
    """Build a ZIP whose recorded member name is exactly *raw_name*.

    ``zipfile.writestr`` truncates a name at an embedded NUL, so this helper
    writes a same-length placeholder and patches the local and central name
    fields directly.

    Parameters
    ----------
    raw_name : bytes
        Exact encoded member name to record.
    content : bytes
        Uncompressed member contents.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.

    Raises
    ------
    AssertionError
        If the generated archive does not contain the expected placeholder
        name in its local and central headers.
    """
    placeholder = b"p" * len(raw_name)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(placeholder.decode("ascii"), content)
    data = bytearray(buffer.getvalue())
    local = data.find(b"PK\x03\x04")
    central = data.find(b"PK\x01\x02")
    if local < 0 or central < 0:
        msg = "fixture headers are missing"
        raise AssertionError(msg)
    local_name = local + 30
    central_name = central + 46
    local_ok = data[local_name : local_name + len(placeholder)] == placeholder
    central_ok = data[central_name : central_name + len(placeholder)] == placeholder
    if not (local_ok and central_ok):
        msg = "fixture placeholder does not match the archive headers"
        raise AssertionError(msg)
    data[local_name : local_name + len(raw_name)] = raw_name
    data[central_name : central_name + len(raw_name)] = raw_name
    return bytes(data)


def archive_limits(
    *,
    max_member_bytes: int = 1024,
    max_total_bytes: int = 4096,
    max_members: int = 10,
) -> ArchiveLimits:
    """Build extraction limits for a test case.

    Parameters
    ----------
    max_member_bytes : int
        Per-member expanded-byte ceiling.
    max_total_bytes : int
        Whole-archive expanded-byte ceiling.
    max_members : int
        Member-count ceiling.

    Returns
    -------
    ArchiveLimits
        Limits carrying the supplied ceilings.
    """
    return ArchiveLimits(
        max_member_bytes=max_member_bytes,
        max_total_bytes=max_total_bytes,
        max_members=max_members,
    )


def published_names(directory: pth.Path) -> list[str]:
    """Return the sorted payload entry names in *directory*.

    The persistent Windows lock file is not payload: it survives every
    extraction by design, so payload assertions compare the remaining entries.

    Returns
    -------
    list[str]
        Sorted entry names excluding the persistent lock file.
    """
    return sorted(
        path.name for path in directory.iterdir() if path.name != LOCK_FILENAME
    )


def assert_extraction_rejected(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    *,
    limits: ArchiveLimits,
    match: str,
    error: type[Exception] = ValueError,
) -> None:
    """Assert extraction rejects the archive and publishes nothing.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Test root; extraction targets ``tmp_path / "output"``.
    archive_bytes : bytes
        Archive expected to be rejected.
    limits : ArchiveLimits
        Extraction ceilings applied to the attempt.
    match : str
        Regular expression matched against the exception text.
    error : type[Exception]
        Expected exception type.
    """
    output_dir = tmp_path / "output"
    with pytest.raises(error, match=match):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=limits,
        )
    if output_dir.exists():
        assert not published_names(output_dir), "no output should be published"


def assert_lexically_rejected(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    *,
    match: str,
) -> None:
    """Assert a lexical rejection happens before the output root exists.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Test root; extraction targets ``tmp_path / "output"``.
    archive_bytes : bytes
        Archive expected to be rejected.
    match : str
        Regular expression matched against the exception text.
    """
    assert_extraction_rejected(
        tmp_path,
        archive_bytes,
        limits=archive_limits(),
        match=match,
    )
    assert not (tmp_path / "output").exists(), (
        "a lexical rejection must precede output directory creation"
    )


_BOUNDARY_PAYLOAD_BYTES = 65_531
_BOUNDARY_COMPRESSED_BYTES = 65_536


def _end_record(*, central_size: int, central_offset: int) -> bytes:
    """Build the end-of-central-directory record for a single member."""
    return struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        central_size,
        central_offset,
        0,
    )


def deflate_member_archive(
    *,
    name: bytes,
    compressed: bytes,
    content_size: int,
    checksum: int,
) -> bytes:
    """Build a single-member DEFLATE ZIP with the supplied metadata.

    The supplied compressed bytes, declared size, and checksum are written
    verbatim; this helper does not validate or derive them.

    Parameters
    ----------
    name : bytes
        Encoded member name.
    compressed : bytes
        Raw DEFLATE payload, including any trailing bytes.
    content_size : int
        Declared uncompressed size.
    checksum : int
        Declared CRC-32 value.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.
    """
    name_length = len(name)
    compressed_size = len(compressed)
    local_fields = (
        20,
        0,
        zipfile.ZIP_DEFLATED,
        0,
        0,
        checksum,
        compressed_size,
        content_size,
        name_length,
        0,
    )
    local = struct.pack("<IHHHHHIIIHH", 0x04034B50, *local_fields) + name
    central_fields = (
        20,
        20,
        0,
        zipfile.ZIP_DEFLATED,
        0,
        0,
        checksum,
        compressed_size,
        content_size,
        name_length,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    central = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, *central_fields) + name
    eocd = _end_record(
        central_size=len(central),
        central_offset=len(local) + compressed_size,
    )
    return local + compressed + central + eocd


def deflate_boundary_archive(*, trailing_bytes: bytes = b"") -> bytes:
    """Build a ZIP whose DEFLATE stream ends exactly on a 64 KiB boundary.

    Parameters
    ----------
    trailing_bytes : bytes
        Bytes appended after the complete DEFLATE stream.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.
    """
    content = b"a" * _BOUNDARY_PAYLOAD_BYTES
    stored_block = (
        b"\x01" + struct.pack("<HH", len(content), 0xFFFF ^ len(content)) + content
    )
    assert len(stored_block) == _BOUNDARY_COMPRESSED_BYTES, "boundary fixture"
    return deflate_member_archive(
        name=b"boundary.json",
        compressed=stored_block + trailing_bytes,
        content_size=len(content),
        checksum=zlib.crc32(content),
    )


def invalid_deflate_archive() -> bytes:
    """Build a ZIP whose DEFLATE payload is not a valid stream.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.
    """
    return deflate_member_archive(
        name=b"invalid.json",
        compressed=b"\xff\xff\xff\xff",
        content_size=4,
        checksum=0,
    )


def high_ratio_output_boundary_archive(*, trailing_bytes: bytes = b"") -> bytes:
    """Build a high-ratio ZIP expanding to 64 KiB plus one output byte.

    Parameters
    ----------
    trailing_bytes : bytes
        Bytes appended after the complete DEFLATE stream.

    Returns
    -------
    bytes
        The complete ZIP archive bytes.
    """
    content = b"a" * (64 * 1024 + 1)
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(content) + compressor.flush()
    return deflate_member_archive(
        name=b"output-boundary.json",
        compressed=compressed + trailing_bytes,
        content_size=len(content),
        checksum=zlib.crc32(content),
    )


class _UnseekableSink:
    """Collect archive bytes from a stream that cannot seek."""

    def __init__(self) -> None:
        """Initialize an empty buffer and mark the sink open."""
        self._buffer = bytearray()
        self._closed = False

    def seekable(self) -> bool:
        """Report that the stream cannot seek, forcing data descriptors."""
        return False

    def writable(self) -> bool:
        """Report that the stream accepts writes."""
        return True

    def write(self, data: bytes | bytearray | memoryview) -> int:
        """Append *data* and return its length."""
        self._buffer.extend(data)
        return len(data)

    def flush(self) -> None:
        """Accept a flush without action."""

    def close(self) -> None:
        """Mark the sink as closed."""
        self._closed = True

    @property
    def closed(self) -> bool:
        """Report whether the sink is closed."""
        return self._closed

    def getvalue(self) -> bytes:
        """Return the collected bytes."""
        return bytes(self._buffer)


def streamed_member_archive(
    name: str = "streamed.json",
    data: bytes = b'{"streamed": true}',
) -> bytes:
    """Return a ZIP whose deflated member uses a data descriptor.

    Parameters
    ----------
    name : str
        Member name recorded in the archive.
    data : bytes
        Uncompressed member contents.

    Returns
    -------
    bytes
        A complete ZIP archive whose DEFLATE member carries a data
        descriptor.
    """
    sink = _UnseekableSink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, data)
    return sink.getvalue()
