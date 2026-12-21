"""Recovery diagnostics preserved across backup-inspection interruption."""

from __future__ import annotations

import json
import typing as typ

import pytest

import benchmarks._archive_backup_copy as backup_copy_module
import benchmarks._archive_backup_inspection as inspection_module
import benchmarks._archive_rollback as rollback_module
from benchmarks._archive_restore import _replace_entry as real_replace_entry
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import archive_limits, zip_bytes
from cuprum.unittests._benchmark_publication_hooks import (
    InstallHook,
    InstallRequest,
    patch_install,
    real_install,
)
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import os
    import pathlib as pth

    from benchmarks._archive_backup_copy import _BackupAttempt


pytestmark = ANCHORED_ONLY


def _interrupted_archive() -> bytes:
    """Return three members so recovery retains two destination backups."""
    return zip_bytes({
        "a.json": b'{"a": true}',
        "b.json": b'{"b": true}',
        "c.json": b'{"c": true}',
    })


def _single_staging_dir(output_dir: pth.Path) -> pth.Path:
    """Return the one staging directory retained for manual recovery."""
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, (
        "the incomplete recovery must retain one staging tree"
    )
    return staging_dirs[0]


def _fail_publication_and_restore_a(monkeypatch: pytest.MonkeyPatch) -> InstallHook:
    """Fail c publication and a restoration to enter incomplete recovery."""

    def replace_entry(parent_fd: int, source_name: str, destination: pth.Path) -> None:
        """Fail the restore of a.json and delegate other renames."""
        if ".restore" in source_name and destination.name == "a.json":
            msg = "restore failed"
            raise OSError(msg)
        real_replace_entry(parent_fd, source_name, destination)

    monkeypatch.setattr(rollback_module, "_replace_entry", replace_entry)

    def install(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Fail c.json publication and publish all earlier members."""
        if request.destination.name == "c.json":
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    return install


def _record_prepared_backups(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[pth.Path, pth.Path]]:
    """Record real backup destinations and paths as publication prepares."""
    prepared: list[tuple[pth.Path, pth.Path]] = []
    real_link = backup_copy_module._link_destination

    def record_backup(
        attempt: _BackupAttempt,
        *,
        source_stat: os.stat_result,
    ) -> object:
        """Record one backup after successful real creation."""
        result = real_link(attempt, source_stat=source_stat)
        prepared.append((attempt.destination, attempt.backup))
        return result

    monkeypatch.setattr(
        "benchmarks._archive_preparation._link_destination",
        record_backup,
    )
    return prepared


def _interrupt_after_first_backup_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Return inspected names after denying the first and interrupting the second."""
    permission = PermissionError("first backup inspection denied")
    permission.add_note("the first backup parent refused access")
    interrupted = KeyboardInterrupt("inspection stopped after the first result")
    inspected_names: list[str] = []
    real_stat_backup = inspection_module._stat_backup_entry

    def stat_backup(parent_fd: int, name: str) -> os.stat_result | None:
        """Fail the first probe and interrupt before the second can finish."""
        inspected_names.append(name)
        if len(inspected_names) == 1:
            raise permission
        if len(inspected_names) == 2:
            raise interrupted
        return real_stat_backup(parent_fd, name)

    monkeypatch.setattr(inspection_module, "_stat_backup_entry", stat_backup)
    return inspected_names


def _prepare_interrupted_case(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> tuple[pth.Path, list[tuple[pth.Path, pth.Path]], list[str]]:
    """Prepare publication failure and the successive backup probe faults."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    for name in ("a.json", "b.json", "c.json"):
        (output_dir / name).write_text(f"original-{name[0]}", encoding="utf-8")
    prepared = _record_prepared_backups(monkeypatch)
    patch_install(monkeypatch, _fail_publication_and_restore_a(monkeypatch))
    inspected_names = _interrupt_after_first_backup_probe(monkeypatch)
    return output_dir, prepared, inspected_names


def _retained_backup_pairs(
    prepared: list[tuple[pth.Path, pth.Path]],
    inspected_names: list[str],
) -> list[tuple[pth.Path, pth.Path]]:
    """Return the backup paths that reached the interrupted inspection."""
    return [
        (destination, backup)
        for destination, backup in prepared
        if backup.name in inspected_names
    ]


def _assert_interruption_failures(
    error: RollbackIncompleteError,
    first_destination: pth.Path,
) -> None:
    """Require both the earlier I/O detail and the later interruption."""
    assert any(
        f"backup inspection for {first_destination}" in failure
        and "first backup inspection denied" in failure
        and "the first backup parent refused access" in failure
        for failure in error.failures
    ), "the prior destination, original permission error, and note remain reported"
    assert any(
        "KeyboardInterrupt" in failure
        and "inspection stopped after the first result" in failure
        for failure in error.failures
    ), "the interruption is reported alongside the earlier inspection failure"


def _assert_conservative_recovery_artefacts(
    output_dir: pth.Path,
    error: RollbackIncompleteError,
    retained: list[tuple[pth.Path, pth.Path]],
) -> None:
    """Check unresolved destinations and retained manifest and backup files."""
    staging = _single_staging_dir(output_dir)
    manifest = json.loads(
        (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
    )
    assert all(
        manifest.get(str(backup)) == destination.relative_to(output_dir).as_posix()
        for destination, backup in retained
    ), "the stale manifest retains each expected backup-to-destination association"
    assert "stale" in str(error), (
        "an interrupted refresh does not present the old backup manifest as current"
    )
    unresolved = json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert set(unresolved["unknown"]) == {
        str(destination) for destination, _ in retained
    }, "every backup destination is published as unknown after interruption"
    assert all(
        backup.is_file()
        and backup.read_text(encoding="utf-8") == f"original-{destination.stem[0]}"
        for destination, backup in retained
    ), "inspection interruption retains each backup with its original contents"


def test_interrupted_backup_inspection_keeps_prior_failure_details(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A later interrupt preserves the earlier failure and backup uncertainty."""
    output_dir, prepared, inspected_names = _prepare_interrupted_case(
        monkeypatch,
        tmp_path,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_interrupted_archive(),
            output_dir=output_dir,
            limits=archive_limits(),
        )

    assert len(inspected_names) == 2, (
        "the first outcome is consumed before inspection starts the interrupted probe"
    )
    assert len(prepared) == 3, "all three existing destinations receive backups"
    retained = _retained_backup_pairs(prepared, inspected_names)
    assert len(retained) == 2, "two retained backups reach the interrupted inspection"
    _assert_interruption_failures(caught.value, prepared[0][0])
    assert set(caught.value.unresolved) >= {
        destination for destination, _ in retained
    }, "every backup destination is conservatively unresolved after interruption"
    _assert_conservative_recovery_artefacts(output_dir, caught.value, retained)
