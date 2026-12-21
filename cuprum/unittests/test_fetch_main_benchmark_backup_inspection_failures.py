"""Backup inspection retains errors while leaving filesystem entries alone."""

from __future__ import annotations

import dataclasses as dc
import typing as typ

import pytest

from benchmarks import _archive_backup_inspection as inspection
from benchmarks._archive_fs import identity
from benchmarks._archive_manifests import ManifestTarget, existing_backups
from benchmarks._archive_state import _FileSignature, _signature_of
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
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


def test_existing_backups_preserves_io_and_value_errors_without_mutation(
    backup_query_case: _BackupQueryCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inspection failures retain their cause and do not alter backup entries."""
    case = backup_query_case
    stat_backup_entry = inspection._stat_backup_entry

    def inspect(parent_fd: int, name: str) -> os.stat_result | None:
        """Fail selected entries and delegate other checks to the real probe."""
        if name in case.inspection_failures:
            raise case.inspection_failures[name]
        return stat_backup_entry(parent_fd, name)

    monkeypatch.setattr(inspection, "_stat_backup_entry", inspect)
    before_entries = frozenset(case.root.iterdir())
    before_state = [
        (
            backup.read_bytes(),
            backup.lstat().st_ino,
            backup.lstat().st_mode,
            backup.lstat().st_mtime_ns,
        )
        for backup in case.backups.values()
    ]

    present, failures = existing_backups(
        case.backups,
        signatures=case.signatures,
        target=case.target,
        parent_identities=case.parent_identities,
    )

    assert present == {
        destination: backup
        for destination, backup in case.backups.items()
        if backup.name not in case.inspection_failures
    }, "only the confirmed regular backup is reported as present"
    assert set(failures) == {
        destination
        for destination, backup in case.backups.items()
        if backup.name in case.inspection_failures
    }, "each failed probe remains associated with its destination"
    assert all(
        failures[destination] is case.inspection_failures[backup.name]
        for destination, backup in case.backups.items()
        if backup.name in case.inspection_failures
    ), "the exact filesystem and validation error objects are preserved"
    assert frozenset(case.root.iterdir()) == before_entries, (
        "inspection does not create or remove filesystem entries"
    )
    after_state = [
        (
            backup.read_bytes(),
            backup.lstat().st_ino,
            backup.lstat().st_mode,
            backup.lstat().st_mtime_ns,
        )
        for backup in case.backups.values()
    ]
    assert after_state == before_state, (
        "inspection leaves backup contents and metadata unchanged"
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

    present, failures = existing_backups(
        case.backups,
        signatures={
            signature_destination: case.signatures[signature_destination],
            directory_destination: case.signatures[directory_destination],
        },
        target=case.target,
        parent_identities=case.parent_identities,
    )

    assert not present, "invalid and unrecorded backups are not confirmed present"
    assert set(failures) == {
        directory_destination,
        signature_destination,
        unrecorded_destination,
    }, "every invalid backup retains its destination"
    assert isinstance(failures[directory_destination], ValueError), (
        "a non-regular backup reports an invalid file kind"
    )
    assert "not a regular file" in str(failures[directory_destination]), (
        "the file-kind failure identifies the rejected condition"
    )
    assert isinstance(failures[signature_destination], ValueError), (
        "a replaced backup reports an invalid signature"
    )
    assert "signature does not match" in str(failures[signature_destination]), (
        "the signature failure identifies the rejected condition"
    )
    assert isinstance(failures[unrecorded_destination], ValueError), (
        "a present backup with no identity record is rejected"
    )
