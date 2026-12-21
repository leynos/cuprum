"""Backup inspection retains errors while leaving filesystem entries alone."""

from __future__ import annotations

import dataclasses as dc
import typing as typ

import pytest

from benchmarks import _archive_backup_inspection as inspection
from benchmarks._archive_backup_inspection import existing_backups
from benchmarks._archive_fs import identity
from benchmarks._archive_manifests import ManifestTarget
from benchmarks._archive_state import _FileSignature, _signature_of
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    collect_backup_inspections,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import os
    import pathlib as pth


pytestmark = ANCHORED_ONLY


@dc.dataclass(frozen=True, slots=True)
class _BackupQueryCase:
    """Pinned output root and backup records used by query regressions."""

    root: pth.Path
    target: ManifestTarget
    backups: dict[pth.Path, pth.Path]
    signatures: dict[pth.Path, _FileSignature]
    parent_identities: dict[pth.Path, tuple[int, int]]
    inspection_failures: cabc.Mapping[str, Exception]


@pytest.fixture
def backup_query_case(
    tmp_path: pth.Path,
) -> cabc.Generator[_BackupQueryCase, None, None]:
    """Keep the output descriptor open while an anchored query is exercised."""
    root = tmp_path / "output"
    root.mkdir()
    backups = {
        root / "unavailable.json": root / "unavailable.backup",
        root / "invalid.json": root / "invalid.backup",
        root / "available.json": root / "available.backup",
    }
    for backup in backups.values():
        backup.write_bytes(f"retained {backup.stem} payload".encode())
    failures = {
        "unavailable.backup": PermissionError("backup inspection denied"),
        "invalid.backup": ValueError("backup inspection rejected the entry"),
    }
    signatures = {
        destination: _signature_of(backup.lstat())
        for destination, backup in backups.items()
    }
    with parent_descriptor(root) as root_fd:
        target = ManifestTarget(
            root, root_fd, identity(root_fd), lambda _length: "token"
        )
        parent_identities = dict.fromkeys(backups, target.output_identity)
        yield _BackupQueryCase(
            root,
            target,
            backups,
            signatures,
            parent_identities,
            failures,
        )


def _deny_selected_backup_probes(
    case: _BackupQueryCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inject the recorded I/O and validation failures into selected probes."""
    stat_backup_entry = inspection._stat_backup_entry

    def inspect(parent_fd: int, name: str) -> os.stat_result | None:
        """Fail selected entries and delegate other checks to the real probe."""
        if name in case.inspection_failures:
            raise case.inspection_failures[name]
        return stat_backup_entry(parent_fd, name)

    monkeypatch.setattr(inspection, "_stat_backup_entry", inspect)


def _backup_filesystem_state(
    case: _BackupQueryCase,
) -> tuple[frozenset[pth.Path], tuple[tuple[bytes, int, int, int], ...]]:
    """Capture entry names and backup content and metadata for readonly checks."""
    entries = frozenset(case.root.iterdir())
    state = tuple(
        (
            backup.read_bytes(),
            backup.lstat().st_ino,
            backup.lstat().st_mode,
            backup.lstat().st_mtime_ns,
        )
        for backup in case.backups.values()
    )
    return entries, state


def _assert_recorded_outcomes(
    case: _BackupQueryCase,
    outcomes: cabc.Mapping[pth.Path, inspection.BackupInspectionOutcome],
) -> None:
    """Check every destination status and preserve each original error."""
    expected_statuses = {
        destination: "error" if backup.name in case.inspection_failures else "present"
        for destination, backup in case.backups.items()
    }
    assert {
        destination: outcome.status for destination, outcome in outcomes.items()
    } == expected_statuses, "each backup retains its expected present or error status"
    assert all(
        outcome.failure is case.inspection_failures.get(case.backups[destination].name)
        for destination, outcome in outcomes.items()
    ), "filesystem and validation errors retain their original identities"


def test_existing_backups_preserves_io_and_value_errors_without_mutation(
    backup_query_case: _BackupQueryCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inspection failures retain their cause and do not alter backup entries."""
    case = backup_query_case
    _deny_selected_backup_probes(case, monkeypatch)
    before_state = _backup_filesystem_state(case)

    outcomes = collect_backup_inspections(
        existing_backups(
            case.backups,
            signatures=case.signatures,
            target=case.target,
            parent_identities=case.parent_identities,
        )
    )
    _assert_recorded_outcomes(case, outcomes)
    assert _backup_filesystem_state(case) == before_state, (
        "inspection leaves backup entries, contents, and metadata unchanged"
    )


def test_existing_backups_explains_wrong_kind_and_missing_signature(
    backup_query_case: _BackupQueryCase,
) -> None:
    """Invalid kinds and unrecorded present backups are never accepted."""
    case = backup_query_case
    directory_destination, signature_destination, unrecorded_destination = case.backups
    directory_backup = case.backups[directory_destination]
    signature_backup = case.backups[signature_destination]
    directory_backup.unlink()
    directory_backup.mkdir()
    signature_backup.write_bytes(b"replacement payload with changed size")

    outcomes = collect_backup_inspections(
        existing_backups(
            case.backups,
            signatures={
                signature_destination: case.signatures[signature_destination],
                directory_destination: case.signatures[directory_destination],
            },
            target=case.target,
            parent_identities=case.parent_identities,
        )
    )
    present = {
        destination: outcome.backup
        for destination, outcome in outcomes.items()
        if outcome.status == "present"
    }
    failures = {
        destination: outcome
        for destination, outcome in outcomes.items()
        if outcome.status == "error"
    }

    assert not present, "invalid and unrecorded backups are not confirmed present"
    assert set(failures) == {
        directory_destination,
        signature_destination,
        unrecorded_destination,
    }, "every invalid backup retains its destination"
    assert isinstance(failures[directory_destination].failure, ValueError), (
        "a non-regular backup reports an invalid file kind"
    )
    assert "not a regular file" in str(failures[directory_destination].failure), (
        "the file-kind failure identifies the rejected condition"
    )
    assert isinstance(failures[signature_destination].failure, ValueError), (
        "a replaced backup reports an invalid signature"
    )
    assert "signature does not match" in str(failures[signature_destination].failure), (
        "the signature failure identifies the rejected condition"
    )
    assert isinstance(failures[unrecorded_destination].failure, ValueError), (
        "a present backup with no identity record is rejected"
    )
