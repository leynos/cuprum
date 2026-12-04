"""Regression tests for colliding benchmark artefact member names.

Two archive records that resolve to the same staged path, whether by an exact
repeat or by a case-insensitive filesystem, must be rejected before any file is
published.
"""

from __future__ import annotations

import io
import typing as typ
import warnings
import zipfile

import pytest

from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import assert_extraction_rejected
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

if typ.TYPE_CHECKING:
    import pathlib as pth


def _duplicate_member_archive() -> bytes:
    """Return an archive holding two records with the same name."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive, warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        archive.writestr("dup.json", b"one")
        archive.writestr("dup.json", b"two")
    return buffer.getvalue()


def test_extract_rejects_duplicate_member_names(tmp_path: pth.Path) -> None:
    """Two records naming the same file are rejected during staging."""
    assert_extraction_rejected(
        tmp_path,
        _duplicate_member_archive(),
        limits=_limits(),
        match="collides with an earlier member",
    )


def test_extract_rejects_case_colliding_member_names(tmp_path: pth.Path) -> None:
    """Members differing only by case collide on a case-insensitive volume."""
    probe = tmp_path / "case-probe"
    probe.write_text("", encoding="utf-8")
    if not (tmp_path / "CASE-PROBE").exists():
        pytest.skip("case-insensitive filesystem required")
    probe.unlink()

    assert_extraction_rejected(
        tmp_path,
        _zip_bytes({"Baseline.json": b"one", "baseline.json": b"two"}),
        limits=_limits(),
        match="collides with an earlier member",
    )


def test_extract_rejects_the_reserved_lock_name(tmp_path: pth.Path) -> None:
    """A member cannot claim the publication lock file's name."""
    assert_extraction_rejected(
        tmp_path,
        _zip_bytes({".cuprum-artefact.lock": b"{}"}),
        limits=_limits(),
        match="reserved",
    )
