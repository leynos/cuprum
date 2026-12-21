"""Regression tests for benchmark artefact publication recovery.

These cases pin the manifests retained when rollback cannot remove or inspect
a published output, the failure behaviour of the unresolved manifest, the
reporting of leftover backups, and the manifest refreshed after a partial
restore.
"""

from __future__ import annotations

import json
import logging
import pathlib as pth
import typing as typ

import pytest

import benchmarks._archive_backup_copy as backup_copy_module
import benchmarks._archive_cleanup as cleanup_module
import benchmarks._archive_recovery as recovery_module
from benchmarks._archive_backup_inspection import BackupInspectionOutcome
from benchmarks._archive_ownership import leaf_signature as _real_leaf_signature
from benchmarks._archive_restore import (
    _replace_entry as _real_replace_entry,
)
from benchmarks._archive_restore import _unlink_entry as _real_unlink_entry
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import (
    InstallHook,
    InstallRequest,
    patch_install,
    real_install,
)
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import os

    from benchmarks._archive_state import _FileSignature

_REAL_LSTAT = pth.Path.lstat
_REAL_UNLINK_BACKUP = cleanup_module._unlink_backup_entry


def _two_member_archive() -> bytes:
    """Return an archive with two baseline members."""
    return _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })


def _three_member_archive() -> bytes:
    """Return an archive with three baseline members."""
    return _zip_bytes({
        "a.json": b'{"a": true}',
        "b.json": b'{"b": true}',
        "c.json": b'{"c": true}',
    })


def _single_staging_dir(output_dir: pth.Path) -> pth.Path:
    """Return the one retained staging directory."""
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    return staging_dirs[0]


def _refuse_output_unlink(parent_fd: int, destination: pth.Path) -> None:
    """Refuse to unlink the newly published output."""
    if destination.name == "a.json":
        msg = "cannot remove"
        raise OSError(msg)
    _real_unlink_entry(parent_fd, destination)


def _refuse_backup_unlink(parent_fd: int, name: str) -> None:
    """Refuse to unlink recovery backups."""
    if ".backup" in name:
        msg = "busy"
        raise OSError(msg)
    _REAL_UNLINK_BACKUP(parent_fd, name)


def _is_a_restore(
    fail_a_restore: bool,
    source_name: str,
    destination: pth.Path,
) -> bool:
    """Return whether this replacement restores a.json's backup."""
    if not fail_a_restore:
        return False
    return ".restore" in source_name and destination.name == "a.json"


def _fail_publication(
    state: dict[str, bool],
    *,
    monkeypatch: pytest.MonkeyPatch,
    fail_name: str,
    fail_a_restore: bool = False,
) -> InstallHook:
    """Return an install hook that fails the named publication.

    The named destination fails and every other destination is published. When
    *fail_a_restore* is set, the restore of ``a.json`` is installed through a
    replacement that fails too, so both failures are exercised together.

    Returns
    -------
    InstallHook
        A hook that fails the named publication and publishes the rest.
    """

    def install(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Fail the configured publication, publishing the rest."""
        if request.destination.name == fail_name:
            state["rollback"] = True
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    if not fail_a_restore:
        return install

    def owner_replace(
        parent_fd: int,
        source_name: str,
        destination: pth.Path,
    ) -> None:
        """Fail the configured restore, applying the rest."""
        if _is_a_restore(fail_a_restore, source_name, destination):
            msg = "restore failed"
            raise OSError(msg)
        _real_replace_entry(parent_fd, source_name, destination)

    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_entry",
        owner_replace,
    )
    return install


def _fail_a_inspection(
    state: dict[str, bool],
    target: pth.Path,
) -> cabc.Callable[[int, str], _FileSignature | None]:
    """Return a signature lookup that fails for *target* during rollback."""

    def signature(parent_fd: int, name: str) -> _FileSignature | None:
        """Fail for the target during rollback."""
        if name == target.name and state.get("rollback"):
            msg = "signature unavailable"
            raise OSError(msg)
        return _real_leaf_signature(parent_fd, name)

    return signature


def _stateful_stat(
    state: dict[str, bool],
) -> cabc.Callable[[pth.Path], object]:
    """Return a lstat lookup that fails for backups during rollback."""

    def lstat(self: pth.Path) -> object:
        """Refuse backup inspection during rollback."""
        if state.get("rollback") and ".backup" in self.name:
            msg = "permission denied"
            raise PermissionError(msg)
        return _REAL_LSTAT(self)

    return lstat


def _raise_oserror(*_args: object, **_kwargs: object) -> None:
    """Raise an I/O failure."""
    msg = "no space left"
    raise OSError(msg)


def _raise_interrupt(*_args: object, **_kwargs: object) -> None:
    """Interrupt the operation."""
    raise KeyboardInterrupt


pytestmark = ANCHORED_ONLY


def test_unremovable_new_output_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A published file that rollback cannot unlink is recorded for removal."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(
        "benchmarks._archive_rollback._unlink_entry",
        _refuse_output_unlink,
    )
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    staging = _single_staging_dir(output_dir)
    unresolved = json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert unresolved == {
        "removals": [str(output_dir / "a.json")],
        "unknown": [],
        "pending": [str(output_dir / "a.json")],
    }, "the manifest must name the published file that still needs removal"


def test_unresolved_manifest_failure_still_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A manifest write failure still raises the incomplete-rollback error."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(
        "benchmarks._archive_rollback._unlink_entry",
        _refuse_output_unlink,
    )
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.write_unresolved_manifest",
        _raise_oserror,
    )

    with pytest.raises(
        RollbackIncompleteError,
        match="rollback incomplete",
    ) as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )
    assert any(
        "unresolved manifest failed (OSError: no space left)" in failure
        for failure in caught.value.failures
    ), "the unresolved-manifest failure must be reported in the recovery error"

    staging = _single_staging_dir(output_dir)
    assert (staging / "backup" / "manifest.json").exists(), (
        "the backup manifest must survive a removals-manifest failure"
    )


def test_unknown_destination_ownership_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A destination that cannot be inspected is recorded for the operator."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    published = output_dir / "a.json"
    state: dict[str, bool] = {}
    inspection = _fail_a_inspection(state, published)
    monkeypatch.setattr("benchmarks._archive_rollback.leaf_signature", inspection)
    monkeypatch.setattr("benchmarks._archive_ownership.leaf_signature", inspection)
    patch_install(
        monkeypatch,
        _fail_publication(
            state,
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    staging = _single_staging_dir(output_dir)
    unresolved = json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert unresolved == {
        "removals": [],
        "unknown": [str(published)],
        "pending": [str(published)],
    }, "the manifest must record the uninspectable destination as still pending"


def test_leftover_backup_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A backup that cannot be removed after publication is reported."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        cleanup_module,
        "_unlink_backup_entry",
        _refuse_backup_unlink,
    )

    with caplog.at_level(logging.WARNING):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "publication should succeed despite the leftover backup"
    )
    assert any(
        "cannot remove recovery backup" in record.message for record in caplog.records
    ), "the leftover backup should be reported"


def test_partial_restore_manifest_lists_only_remaining_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A consumed backup is removed from the retained manifest."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    originals = {
        "a.json": "original-a",
        "b.json": "original-b",
        "c.json": "original-c",
    }
    for name, content in originals.items():
        (output_dir / name).write_text(content, encoding="utf-8")
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="c.json",
            fail_a_restore=True,
        ),
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_three_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    staging = _single_staging_dir(output_dir)
    manifest = json.loads(
        (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
    )
    destinations = set(manifest.values())
    assert "a.json" in destinations, "the failed restore's backup must remain"
    assert "b.json" not in destinations, "the consumed backup must be removed"
    for backup_name, destination_name in manifest.items():
        assert (
            pth.Path(backup_name).read_text(encoding="utf-8")
            == originals[destination_name]
        ), "each retained backup must hold the original bytes of its destination"


def _fail_backup_parent(*_args: object, **_kwargs: object) -> typ.Never:
    """Make the descriptor-relative recovery probe unavailable."""
    msg = "backup parent unavailable"
    raise OSError(msg)


def test_inaccessible_backup_is_retained(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup that cannot be inspected is reported instead of vanishing."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    state: dict[str, bool] = {}
    prepared: list[pth.Path] = []
    real_link = backup_copy_module._link_destination

    def record_backup(
        attempt: backup_copy_module._BackupAttempt,
        *,
        source_stat: os.stat_result,
    ) -> object:
        """Record the prepared backup path and delegate creation."""
        created = real_link(attempt, source_stat=source_stat)
        prepared.append(attempt.backup)
        return created

    monkeypatch.setattr(
        "benchmarks._archive_preparation._link_destination",
        record_backup,
    )
    patch_install(
        monkeypatch,
        _fail_publication(
            state,
            monkeypatch=monkeypatch,
            fail_name="b.json",
            fail_a_restore=True,
        ),
    )

    monkeypatch.setattr(
        "benchmarks._archive_backup_inspection.open_existing_parent",
        _fail_backup_parent,
    )

    with pytest.raises(
        RollbackIncompleteError,
        match="rollback incomplete",
    ) as excinfo:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    # An uninspectable backup is never presented as confirmed present; the
    # destination stays unresolved so the operator is told to check it.
    assert output_dir / "a.json" in excinfo.value.unresolved, "backup unresolved"
    assert any(
        str(output_dir / "a.json") in failure and "backup parent unavailable" in failure
        for failure in excinfo.value.failures
    ), "the inspection error and destination must survive in the report"
    staging = _single_staging_dir(output_dir)
    unresolved = json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert str(output_dir / "a.json") in unresolved["unknown"], (
        "the uninspectable destination must be listed under unknown"
    )
    manifest = json.loads(
        (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
    )
    assert "a.json" not in manifest.values(), (
        "the uninspectable backup must not be listed as confirmed present"
    )
    assert len(prepared) == 1, "exactly one pre-existing destination was backed up"
    assert prepared[0].read_text(encoding="utf-8") == "keep", (
        "the retained backup must still hold the original bytes"
    )


def test_interrupted_manifest_update_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupt during manifest bookkeeping still retains staging."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(
        "benchmarks._archive_rollback._unlink_entry",
        _refuse_output_unlink,
    )
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.write_backup_manifest",
        _raise_interrupt,
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.write_unresolved_manifest",
        _raise_interrupt,
    )

    with pytest.raises(
        RollbackIncompleteError,
        match="rollback incomplete",
    ) as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )
    assert any(
        "unresolved manifest failed (KeyboardInterrupt: )" in failure
        for failure in caught.value.failures
    ), "the interrupted unresolved-manifest write must be reported"

    _single_staging_dir(output_dir)


def _prepare_manifest_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> pth.Path:
    """Force an incomplete rollback that needs a backup manifest rewrite."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(
        "benchmarks._archive_rollback._unlink_entry",
        _refuse_output_unlink,
    )
    patch_install(
        monkeypatch,
        _fail_publication({}, monkeypatch=monkeypatch, fail_name="b.json"),
    )

    def refuse_manifest(*_args: object, **_kwargs: object) -> None:
        """Fail the backup-manifest rewrite."""
        msg = "disk went away"
        raise OSError(msg)

    monkeypatch.setattr(recovery_module, "write_backup_manifest", refuse_manifest)
    return output_dir


def test_backup_manifest_probe_failure_is_reported_as_stale(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An inaccessible manifest probe cannot claim it is missing or refreshed."""
    output_dir = _prepare_manifest_failure(monkeypatch, tmp_path)

    def refuse_probe(*_args: object, **_kwargs: object) -> bool:
        """Fail inspection of the backup manifest."""
        msg = "probe unavailable"
        raise OSError(msg)

    monkeypatch.setattr(recovery_module, "backup_manifest_exists", refuse_probe)

    with pytest.raises(RollbackIncompleteError) as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    message = str(caught.value)
    assert "probe unavailable" in message, "the manifest probe error must be reported"
    assert "stale" in message, "an uninspectable manifest must be reported stale"
    assert "missing" not in message, "probe failure must not imply manifest absence"
    assert "refreshed" not in message, "probe failure must not imply refresh success"
    _single_staging_dir(output_dir)


def test_manifest_failure_detail_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed manifest write keeps its detail and marks the manifest stale."""
    output_dir = _prepare_manifest_failure(monkeypatch, tmp_path)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    message = str(caught.value)
    assert "disk went away" in message, (
        "the manifest failure's own message must survive into the report"
    )
    assert "stale" in message, (
        "an unrefreshed manifest must be described as stale, not presented as current"
    )
    _single_staging_dir(output_dir)


def test_unpublished_staged_payload_is_removed_with_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A staged payload that never landed leaves no file behind."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    # `a.json` was published and rolled back; `b.json` never landed. Both the
    # staged payloads and the backup are gone with the staging tree, because
    # the rollback settled every destination.
    assert published_names(output_dir) == [], (
        "a completed rollback must leave neither payloads nor staging behind"
    )


def test_uninspectable_backup_failure_survives_as_incomplete_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An error while inspecting backups still raises the recovery error."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    # Leaving `a.json` absent makes rollback attempt a removal, which the
    # refused unlink turns into a recorded failure and thus incomplete
    # recovery -- the only path that writes the manifests.
    monkeypatch.setattr(
        "benchmarks._archive_rollback._unlink_entry",
        _refuse_output_unlink,
    )
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )

    def refuse_inspection(*_args: object, **_kwargs: object) -> None:
        """Fail the backup-inspection step outright."""
        msg = "inspection crashed"
        raise RuntimeError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_recovery.existing_backups",
        refuse_inspection,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert "inspection crashed" in str(caught.value), (
        "an inspection failure must be reported rather than replacing the error"
    )
    _single_staging_dir(output_dir)


def _assert_unresolved_manifest(
    output_dir: pth.Path,
    *,
    unknown: pth.Path,
    removal: pth.Path,
) -> None:
    """Require both entries in the retained manifest, not only in the error."""
    retained = _single_staging_dir(output_dir)
    unresolved = json.loads(
        (retained / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert str(unknown) in unresolved["unknown"], (
        f"the uninspectable destination must be in unknown; found {unresolved!r}"
    )
    assert str(removal) in unresolved["removals"], (
        f"the unremovable output must be in removals; found {unresolved!r}"
    )


def _report_everything_uninspectable(
    backups: cabc.Mapping[pth.Path, pth.Path],
    **_kwargs: object,
) -> cabc.Iterator[BackupInspectionOutcome]:
    """Yield an error outcome for every backup destination."""
    for destination, backup in backups.items():
        yield BackupInspectionOutcome(
            destination=destination,
            backup=backup,
            status="error",
            failure=ValueError("backup intentionally uninspectable"),
        )


def test_uninspectable_backup_is_written_to_the_unresolved_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A destination whose backup cannot be inspected appears in the manifest."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    # `c.json` exists, so preparation takes a backup of it; `a.json` is absent,
    # so its failed removal is what makes recovery incomplete.
    (output_dir / "c.json").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        "benchmarks._archive_rollback._unlink_entry",
        _refuse_output_unlink,
    )
    patch_install(
        monkeypatch,
        _fail_publication(
            {},
            monkeypatch=monkeypatch,
            fail_name="b.json",
        ),
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.existing_backups",
        _report_everything_uninspectable,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"a": true}',
                "b.json": b'{"b": true}',
                "c.json": b'{"c": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    # A writer that dropped `unknown` whenever `removals` is non-empty would
    # pass a spy-only check, so the retained file is what is asserted.
    _assert_unresolved_manifest(
        output_dir,
        unknown=output_dir / "c.json",
        removal=output_dir / "a.json",
    )
