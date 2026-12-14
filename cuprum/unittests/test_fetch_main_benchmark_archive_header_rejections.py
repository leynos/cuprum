"""Rejection cases for benchmark archive member headers and descriptors.

These cases pin the errors raised when local metadata, ZIP64 local sizes, or
data descriptors disagree with the central record.
"""

from __future__ import annotations

import typing as typ
import zipfile

import pytest

from cuprum.unittests._artefact_archive_header_support import (
    _extend_compressed_size_past_region,
    _patch_central_descriptor_flag,
    _patch_descriptor_field,
    _patch_local_crc,
    _patch_local_descriptor_flag,
    _patch_local_size,
    _patch_zip64_extra_id,
    _patch_zip64_extra_size,
    _patch_zip64_local_extra,
    _remove_descriptor,
    _truncate_descriptor,
)
from cuprum.unittests._artefact_archive_stream_support import (
    zip64_descriptor_archive,
    zip64_local_header_archive,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    assert_extraction_rejected,
    streamed_member_archive,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

if typ.TYPE_CHECKING:
    import pathlib as pth

_BASELINE_ARCHIVE = _zip_bytes({"baseline.json": b'{"baseline": true}'})


def _broken_descriptor(
    *,
    field: typ.Literal["crc", "compressed", "uncompressed"],
    value: int,
) -> bytes:
    """Return a streamed archive with one descriptor field changed."""
    return _patch_descriptor_field(
        streamed_member_archive(),
        field=field,
        value=value,
        zip64=False,
    )


@pytest.mark.parametrize(
    ("archive_bytes", "match"),
    [
        pytest.param(
            _patch_central_descriptor_flag(_BASELINE_ARCHIVE),
            "mismatched descriptor flags",
            id="flag-central-only",
        ),
        pytest.param(
            _patch_local_descriptor_flag(_BASELINE_ARCHIVE),
            "mismatched descriptor flags",
            id="flag-local-only",
        ),
        pytest.param(
            _patch_local_crc(_BASELINE_ARCHIVE, 0),
            "mismatched local CRC",
            id="local-crc",
        ),
        pytest.param(
            _patch_local_size(_BASELINE_ARCHIVE, compressed=1),
            "mismatched local sizes",
            id="local-compressed-size",
        ),
        pytest.param(
            _patch_local_size(_BASELINE_ARCHIVE, uncompressed=1),
            "mismatched local sizes",
            id="local-uncompressed-size",
        ),
        pytest.param(
            _broken_descriptor(field="crc", value=0),
            "disagrees with its central record",
            id="descriptor-crc",
        ),
        pytest.param(
            _broken_descriptor(field="compressed", value=1),
            "disagrees with its central record",
            id="descriptor-compressed-size",
        ),
        pytest.param(
            _broken_descriptor(field="uncompressed", value=1),
            "disagrees with its central record",
            id="descriptor-uncompressed-size",
        ),
        pytest.param(
            _remove_descriptor(streamed_member_archive()),
            "missing its data descriptor",
            id="missing-descriptor",
        ),
        pytest.param(
            _truncate_descriptor(streamed_member_archive(), keep=8),
            "truncated data descriptor",
            id="truncated-descriptor",
        ),
        pytest.param(
            _patch_local_size(
                _zip_bytes({"baseline.json": b"{}"}),
                compressed=0xFFFFFFFF,
                uncompressed=0xFFFFFFFF,
            ),
            "without a ZIP64 extra field",
            id="missing-extra-field",
        ),
        pytest.param(
            _patch_zip64_local_extra(
                zip64_local_header_archive(),
                compressed=1,
            ),
            "mismatched ZIP64 local sizes",
            id="mismatched-local-size",
        ),
        pytest.param(
            _patch_zip64_extra_size(zip64_descriptor_archive(), 0),
            "truncated ZIP64 extra field",
            id="truncated-extra-field",
        ),
        pytest.param(
            _patch_zip64_extra_size(zip64_local_header_archive(), 0xFFFF),
            "truncated local extra field",
            id="truncated-local-extra",
        ),
        pytest.param(
            _patch_zip64_extra_id(
                _patch_zip64_extra_size(zip64_local_header_archive(), 10),
                0x0002,
            ),
            "malformed local extra field",
            id="malformed-local-extra",
        ),
        pytest.param(
            _extend_compressed_size_past_region(_zip_bytes({"a.json": b"aaaa"})),
            "extends past its member region",
            id="compressed-size-past-region",
        ),
        pytest.param(
            _patch_descriptor_field(
                zip64_descriptor_archive(),
                field="compressed",
                value=1,
                zip64=True,
            ),
            "disagrees with its central record",
            id="zip64-descriptor-mismatch",
        ),
        pytest.param(
            _patch_zip64_extra_id(zip64_descriptor_archive(), 0x0002),
            "without a ZIP64 extra field",
            id="wrong-zip64-extra-id",
        ),
        pytest.param(
            _patch_zip64_local_extra(
                zip64_local_header_archive(),
                uncompressed=1,
            ),
            "mismatched ZIP64 local sizes",
            id="uncompressed-local-size-mismatch",
        ),
    ],
)
def test_extract_rejects_inconsistent_members(
    tmp_path: pth.Path,
    archive_bytes: bytes,
    match: str,
) -> None:
    """Local metadata and descriptors must agree with the central record."""
    assert_extraction_rejected(
        tmp_path,
        archive_bytes,
        limits=_limits(),
        match=match,
        error=zipfile.BadZipFile,
    )
