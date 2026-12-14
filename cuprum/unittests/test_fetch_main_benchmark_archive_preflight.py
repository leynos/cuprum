"""Regression tests for benchmark artefact archive preflight checks.

These cases pin the end-record, ZIP64, and directory-shape rejection that runs
before ``ZipFile`` constructs its central directory.
"""

from __future__ import annotations

import io
import struct
import typing as typ
import zipfile

import pytest

from benchmarks import _artefact_archive
from benchmarks._archive_zip64_layout import (
    _RecordContext,
    _RecordWalkBudget,
    _zip64_record_matches,
)
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_comment_support import (
    fake_decoy_start_comment_archive,
    fake_zip64_record_comment_archive,
    locator_like_comment_archive,
    locator_outside_comment_archive,
)
from cuprum.unittests._artefact_archive_support import (
    _PreflightRejection,
    assert_rejected_before_zip,
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._artefact_archive_zip64_support import (
    prepended_zip64_layout_archive,
    zip64_layout_archive,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def _zip64_sentinel_archive() -> bytes:
    """Return an archive whose end-record directory fields are sentinels."""
    archive_bytes = bytearray(_zip_bytes({"baseline.json": b"{}"}))
    eocd_offset = archive_bytes.rfind(b"PK\x05\x06")
    assert eocd_offset >= 0, "fixture should contain an end record"
    archive_bytes[eocd_offset + 16 : eocd_offset + 20] = b"\xff\xff\xff\xff"
    return bytes(archive_bytes)


def test_zip64_layout_fixture_is_readable() -> None:
    """The genuine ZIP64 fixture is a valid archive before the preflight."""
    archive_bytes = zip64_layout_archive()

    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert archive.read("baseline.json") == b"{}", (
            "the fixture should be a readable ZIP64 archive"
        )


def test_extract_accepts_a_locator_like_comment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A locator signature inside a central comment does not reject the archive."""
    output_dir = tmp_path / "output"
    parser_inputs: list[bytes] = []
    real_open = _artefact_archive._open_zip

    def recording_open(source: io.BytesIO) -> zipfile.ZipFile:
        """Record the parser input and delegate to the real seam."""
        parser_inputs.append(source.getvalue())
        return real_open(source)

    monkeypatch.setattr(
        "benchmarks._artefact_archive._open_zip",
        recording_open,
    )

    extracted = extract_artefact_archive(
        archive_bytes=locator_like_comment_archive(),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert parser_inputs, "the locator-like comment must reach the parser"
    eocd = parser_inputs[0].rfind(b"PK\x05\x06")
    assert parser_inputs[0][eocd - 20 : eocd - 16] == b"\x00\x00\x00\x00", (
        "the verified comment signature must be neutralized for the parser"
    )
    assert [path.name for path in extracted] == ["baseline.json"], (
        "the member should still be published"
    )
    assert extracted[0].read_bytes() == b"{}", (
        "the member should hold the archived bytes"
    )
    assert published_names(output_dir) == ["baseline.json"], (
        "only the member should be published"
    )


@pytest.mark.parametrize(
    ("archive_bytes", "expected_name", "expected_bytes"),
    [
        pytest.param(
            fake_zip64_record_comment_archive(),
            "fake-record.json",
            b"A",
            id="fake-record",
        ),
        pytest.param(
            fake_decoy_start_comment_archive(),
            "baseline.json",
            b"{}",
            id="fake-decoy-start",
        ),
    ],
)
def test_extract_accepts_fake_zip64_content_inside_a_comment(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    expected_name: str,
    expected_bytes: bytes,
) -> None:
    """Forged ZIP64 content inside a file comment is not an archive layout."""
    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=tmp_path / "output",
        limits=_limits(),
    )

    assert [path.name for path in extracted] == [expected_name], (
        "the comment's member should still be published"
    )
    assert extracted[0].read_bytes() == expected_bytes, (
        "the comment's member should hold the archived bytes"
    )


def test_zip64_record_matches_rejects_a_negative_shift() -> None:
    """A record before the classic directory end is not a genuine locator."""
    buffer = bytearray(256)
    name = b"decoy.json"
    central = (
        struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            20,
            20,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            len(name),
            0,
            0,
            0,
            0,
            0,
            100,
        )
        + name
    )
    assert len(central) == 56, "fixture central record should fill its region"
    buffer[0:56] = central
    zip64 = struct.pack(
        "<IQHHIIQQQQ",
        0x06064B50,
        52,
        45,
        45,
        0,
        0,
        0,
        0,
        56,
        100,
    )
    buffer[56:120] = zip64

    assert not _zip64_record_matches(
        bytes(buffer),
        56,
        context=_RecordContext(
            locator_offset=120,
            record_offset=156,
            budget=_RecordWalkBudget(10),
        ),
    ), "a negative prefix shift must be rejected even with a valid directory"


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _PreflightRejection(
                archive_bytes=_zip64_sentinel_archive(),
                limits=_limits(),
                match="ZIP64 archives are not supported",
            ),
            id="sentinel-fields",
        ),
        pytest.param(
            _PreflightRejection(
                archive_bytes=zip64_layout_archive(),
                limits=_limits(),
                match="ZIP64 archives are not supported",
            ),
            id="end-record-and-locator",
        ),
        pytest.param(
            _PreflightRejection(
                archive_bytes=prepended_zip64_layout_archive(),
                limits=_limits(),
                match="ZIP64 archives are not supported",
            ),
            id="prepended-layout",
        ),
        pytest.param(
            _PreflightRejection(
                archive_bytes=locator_outside_comment_archive(),
                limits=_limits(),
                match="outside the final file comment",
                error=zipfile.BadZipFile,
            ),
            id="locator-outside-comment",
        ),
    ],
)
def test_extract_rejects_invalid_layouts_before_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    case: _PreflightRejection,
) -> None:
    """Invalid ZIP64 layouts and unclassified locators fail before parsing."""
    assert_rejected_before_zip(monkeypatch, tmp_path, case=case)


def test_extract_rejects_ambiguous_end_records_before_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A later, inconsistent end record is rejected rather than skipped."""
    archive_bytes = _zip_bytes({"baseline.json": b"{}"}) + (
        b"PK\x05\x06" + b"\x00" * 18 + b"\xff\xff"
    )

    assert_rejected_before_zip(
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
    assert_rejected_before_zip(
        monkeypatch,
        tmp_path,
        case=_PreflightRejection(
            archive_bytes=b"not a zip archive",
            limits=_limits(),
            match="end-of-central-directory",
            error=zipfile.BadZipFile,
        ),
    )
