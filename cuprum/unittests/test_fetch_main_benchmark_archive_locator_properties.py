"""Property coverage for locator-shaped central file comments.

A final file comment that ends in a locator signature must not be mistaken for
an archive-level ZIP64 layout.
"""

from __future__ import annotations

import dataclasses as dc
import io
import struct
import zipfile

from hypothesis import example, given, settings
from hypothesis import strategies as st

from benchmarks._archive_preflight import preflight_archive

_ZIP64_LOCATOR_SIGNATURE = 0x07064B50


def _locator(record_offset: int) -> bytes:
    """Return a locator-shaped 20-byte sequence."""
    return struct.pack("<IIQI", _ZIP64_LOCATOR_SIGNATURE, 0, record_offset, 1)


def _archive_with_comment(*, prefix: bytes, record_offset: int) -> bytes:
    """Build a one-member archive whose final comment ends with a locator."""
    info = zipfile.ZipInfo("baseline.json")
    info.comment = prefix + _locator(record_offset)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(info, b"{}")
    return buffer.getvalue()


@dc.dataclass(frozen=True, slots=True)
class _CommentCase:
    """One generated locator-shaped final comment."""

    prefix: str
    record_offset: int
    use_classic_end: bool


_COMMENT_CASES = st.builds(
    _CommentCase,
    prefix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", max_size=64),
    record_offset=st.integers(min_value=0, max_value=0xFFFF),
    use_classic_end=st.booleans(),
)


@given(case=_COMMENT_CASES)
@example(case=_CommentCase(prefix="", record_offset=0, use_classic_end=False))
@example(case=_CommentCase(prefix="comment", record_offset=0, use_classic_end=True))
@settings(max_examples=30, deadline=None)
def test_locator_shaped_comments_are_not_archive_level_zip64(
    case: _CommentCase,
) -> None:
    """A locator-shaped final comment is treated as a comment, not ZIP64."""
    trial = _archive_with_comment(prefix=case.prefix.encode(), record_offset=0)
    classic_end = trial.rfind(b"PK\x05\x06")
    chosen_offset = classic_end if case.use_classic_end else case.record_offset
    archive_bytes = _archive_with_comment(
        prefix=case.prefix.encode(),
        record_offset=chosen_offset,
    )

    layout = preflight_archive(archive_bytes, max_members=10)

    assert layout.parser_comment_offset is not None, (
        "the verified locator-shaped comment should be neutralized for ZipFile"
    )


def test_locator_helper_keeps_its_shape() -> None:
    """The generated locator is a complete twenty-byte sequence."""
    assert len(_locator(0)) == 20, "a locator should be 20 bytes"
