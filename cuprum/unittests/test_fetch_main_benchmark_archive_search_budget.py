"""Extraction-boundary tests for ZIP64 search and walk budgets.

These cases pin the candidate-search limit and the shared record-visit budget,
including the fail-closed rejection when either is exhausted.
"""

from __future__ import annotations

import io
import typing as typ
import zipfile

import pytest

from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_comment_support import (
    fake_complete_directory_comment_archive,
)
from cuprum.unittests._artefact_archive_search_support import (
    long_candidate_prefix_archive,
    many_zip64_signatures_archive,
    shared_budget_archive,
)
from cuprum.unittests._artefact_archive_support import (
    _PreflightRejection,
    assert_rejected_before_zip,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_zip64_support import (
    ambiguous_prefixed_locator_comment_archive,
    overlapping_zip64_prefix_archive,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def _assert_rejected_as_zip64(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    archive_bytes: bytes,
) -> None:
    """Assert extraction rejects an archive-level ZIP64 layout before ZipFile."""
    assert_rejected_before_zip(
        monkeypatch,
        tmp_path,
        case=_PreflightRejection(
            archive_bytes=archive_bytes,
            limits=_limits(),
            match="ZIP64 archives are not supported",
        ),
    )


def test_extract_rejects_a_long_candidate_directory_prefix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A long shared candidate prefix cannot exhaust the record-walk budget."""
    archive_bytes = long_candidate_prefix_archive()
    with (
        pytest.raises(zipfile.BadZipFile),
        zipfile.ZipFile(io.BytesIO(archive_bytes)),
    ):
        pass

    _assert_rejected_as_zip64(monkeypatch, tmp_path, archive_bytes)


@pytest.mark.parametrize(
    ("archive_bytes", "should_extract"),
    [
        pytest.param(
            many_zip64_signatures_archive(1023),
            True,
            id="candidates-below-limit",
        ),
        pytest.param(
            many_zip64_signatures_archive(1024),
            False,
            id="candidates-at-limit",
        ),
        pytest.param(
            shared_budget_archive(candidates=2),
            True,
            id="walk-budget-at-limit",
        ),
        pytest.param(
            shared_budget_archive(candidates=3),
            False,
            id="walk-budget-shared-exceeded",
        ),
    ],
)
def test_extract_applies_zip64_search_budgets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    archive_bytes: bytes,
    should_extract: bool,
) -> None:
    """The candidate and record-walk budgets fail closed at their limits."""
    if not should_extract:
        _assert_rejected_as_zip64(monkeypatch, tmp_path, archive_bytes)
        return

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=tmp_path / "output",
        limits=_limits(),
    )
    assert [path.name for path in extracted] == ["baseline.json"], (
        "classification that stays within the budgets should extract the member"
    )


@pytest.mark.parametrize(
    ("archive_bytes", "expected_names"),
    [
        pytest.param(
            ambiguous_prefixed_locator_comment_archive()[0],
            ("",),
            id="ambiguous-comment",
        ),
        pytest.param(
            overlapping_zip64_prefix_archive(),
            ("baseline.json",),
            id="overlapping-layout",
        ),
        pytest.param(
            overlapping_zip64_prefix_archive(extensible=b"\x00" * 8),
            None,
            id="variable-length-record",
        ),
        pytest.param(
            fake_complete_directory_comment_archive(),
            ("decoy.json",),
            id="complete-decoy-comment",
        ),
        pytest.param(
            overlapping_zip64_prefix_archive(classic_offset_shift=1),
            ("baseline.json",),
            id="mismatched-coordinates",
        ),
    ],
)
def test_extract_rejects_ambiguous_zip64_layouts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    archive_bytes: bytes,
    expected_names: tuple[str, ...] | None,
) -> None:
    """Ambiguous ZIP64 interpretations are rejected before ZipFile."""
    if expected_names is None:
        with (
            pytest.raises(zipfile.BadZipFile),
            zipfile.ZipFile(io.BytesIO(archive_bytes)),
        ):
            pass
    else:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            assert tuple(archive.namelist()) == expected_names, (
                "the fixture must open under a ZIP64 interpretation"
            )

    _assert_rejected_as_zip64(monkeypatch, tmp_path, archive_bytes)
