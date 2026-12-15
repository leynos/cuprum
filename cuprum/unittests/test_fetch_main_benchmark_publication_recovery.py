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

from benchmarks._archive_manifests import (
    write_unresolved_manifest as _real_write_unresolved_manifest,
)
from benchmarks._archive_publication import RollbackIncompleteError
from benchmarks._archive_publication import (
    _file_signature as _real_file_signature,
)
from benchmarks._archive_publication import (
    _replace_path as _real_replace_path,
)
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_state import _FileSignature

_REAL_UNLINK = pth.Path.unlink
_REAL_STAT = pth.Path.stat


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


def _refuse_output_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
    """Refuse to unlink the newly published output."""
    if self.name == "a.json":
        msg = "cannot remove"
        raise OSError(msg)
    _REAL_UNLINK(self, missing_ok=missing_ok)


def _refuse_backup_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
    """Refuse to unlink recovery backups."""
    if ".backup" in self.name:
        msg = "busy"
        raise OSError(msg)
    _REAL_UNLINK(self, missing_ok=missing_ok)


def _is_a_restore(
    fail_a_restore: bool,
    source: pth.Path,
    destination: pth.Path,
) -> bool:
    """Return whether this replacement restores a.json's backup."""
    if not fail_a_restore:
        return False
    return ".restore" in source.name and destination.name == "a.json"


def _fail_publication(
    state: dict[str, bool],
    *,
    fail_name: str,
    fail_a_restore: bool = False,
) -> cabc.Callable[[pth.Path, pth.Path], None]:
    """Return a replacement that fails the named publication."""

    def replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail the configured publication or restore."""
        if destination.name == fail_name:
            state["rollback"] = True
            msg = "publication failed"
            raise OSError(msg)
        if _is_a_restore(fail_a_restore, source, destination):
            msg = "restore failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    return replace


def _fail_a_inspection(
    state: dict[str, bool],
    target: pth.Path,
) -> cabc.Callable[..., _FileSignature | None]:
    """Return a signature lookup that fails for *target* during rollback."""

    def signature(
        path: pth.Path,
        *,
        follow_symlinks: bool = True,
    ) -> _FileSignature | None:
        """Fail for the target during rollback."""
        if path == target and state.get("rollback"):
            msg = "signature unavailable"
            raise OSError(msg)
        return _real_file_signature(path, follow_symlinks=follow_symlinks)

    return signature


def _stateful_stat(
    state: dict[str, bool],
) -> cabc.Callable[[pth.Path], object]:
    """Return a stat lookup that fails for backups during rollback."""

    def stat(
        self: pth.Path,
        *,
        follow_symlinks: bool = True,
    ) -> object:
        """Refuse backup inspection during rollback."""
        if state.get("rollback") and ".backup" in self.name:
            msg = "permission denied"
            raise PermissionError(msg)
        return _REAL_STAT(self, follow_symlinks=follow_symlinks)

    return stat


def _raise_oserror(*_args: object, **_kwargs: object) -> None:
    """Raise an I/O failure."""
    msg = "no space left"
    raise OSError(msg)


def _raise_interrupt(*_args: object, **_kwargs: object) -> None:
    """Interrupt the operation."""
    raise KeyboardInterrupt


def test_unremovable_new_output_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A published file that rollback cannot unlink is recorded for removal."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(pth.Path, "unlink", _refuse_output_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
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
    monkeypatch.setattr(pth.Path, "unlink", _refuse_output_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.write_unresolved_manifest",
        _raise_oserror,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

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
    monkeypatch.setattr(
        "benchmarks._archive_publication._file_signature",
        _fail_a_inspection(state, published),
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication(state, fail_name="b.json"),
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
        "pending": [],
    }, "the manifest must record the uninspectable destination"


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
    monkeypatch.setattr(pth.Path, "unlink", _refuse_backup_unlink)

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
    for name in ("a.json", "b.json", "c.json"):
        (output_dir / name).write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="c.json", fail_a_restore=True),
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
    monkeypatch.setattr(pth.Path, "stat", _stateful_stat(state))
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication(state, fail_name="b.json", fail_a_restore=True),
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
    assert output_dir / "a.json" in excinfo.value.unresolved, (
        "the uninspectable backup's destination must be reported unresolved"
    )
    _single_staging_dir(output_dir)


def test_interrupted_manifest_update_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupt during manifest bookkeeping still retains staging."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(pth.Path, "unlink", _refuse_output_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.update_backup_manifest",
        _raise_interrupt,
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.write_unresolved_manifest",
        _raise_interrupt,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    _single_staging_dir(output_dir)


def test_manifest_failure_detail_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed manifest write keeps its detail and marks the manifest stale."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    # Leaving `a.json` absent makes rollback attempt a removal, which the
    # refused unlink turns into a recorded failure and thus incomplete
    # recovery -- the only path that writes the manifests.
    monkeypatch.setattr(pth.Path, "unlink", _refuse_output_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
    )

    def refuse_manifest(*_args: object, **_kwargs: object) -> None:
        """Fail the backup-manifest rewrite with a recognizable message."""
        msg = "disk went away"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_recovery.update_backup_manifest",
        refuse_manifest,
    )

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


def test_prepared_temporary_cleanup_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A real temporary that cannot be unlinked is named in the report."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    unprepared: list[pth.Path] = []
    moved: list[pth.Path] = []
    real_unlink = pth.Path.unlink

    def refuse_output_and_record_temp(
        self: pth.Path,
        *,
        missing_ok: bool = False,
    ) -> None:
        """Refuse `a.json`'s removal and the surviving temporary's removal."""
        if self.name == "a.json":
            msg = "cannot remove"
            raise OSError(msg)
        if ".payload" in self.name and self.exists():
            # `b.json` failed to publish, so only its temporary survives;
            # `a.json`'s was renamed over the destination.
            unprepared.append(self)
            msg = "temporary is busy"
            raise OSError(msg)
        if ".payload" in self.name:
            moved.append(self)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(pth.Path, "unlink", refuse_output_and_record_temp)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert unprepared, "the fixture must reach the surviving temporary"
    assert moved, "the published temporary must have been renamed away"
    message = str(caught.value)
    assert "prepared temporaries" in message, (
        "a failed temporary cleanup must be named in the recovery report"
    )
    for temporary in moved:
        assert not temporary.exists(), (
            "a temporary that was renamed into place no longer exists"
        )
        # The published destination and the temporary share a stem, so only
        # the cleanup clause is checked for this name.
        cleanup_clause = message.split("prepared temporaries:", 1)[-1]
        assert str(temporary) not in cleanup_clause, (
            "a temporary that was already published must not be reported as left behind"
        )
    for temporary in unprepared:
        assert str(temporary) in message, (
            "each temporary left behind must be named so the operator can find it"
        )
    _single_staging_dir(output_dir)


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
    monkeypatch.setattr(pth.Path, "unlink", _refuse_output_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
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
    seen: list[set[pth.Path]] = []
    real_write = _real_write_unresolved_manifest

    def record_unknown(
        staging_dir: pth.Path,
        *,
        removals: cabc.Iterable[pth.Path],
        unknown: cabc.Iterable[pth.Path],
        pending: cabc.Iterable[pth.Path],
    ) -> None:
        """Record the unknown set the manifest is asked to publish."""
        seen.append(set(unknown))
        real_write(
            staging_dir,
            removals=removals,
            unknown=unknown,
            pending=pending,
        )

    monkeypatch.setattr(pth.Path, "unlink", _refuse_output_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _fail_publication({}, fail_name="b.json"),
    )

    def report_uninspectable(
        backups: cabc.Mapping[pth.Path, pth.Path],
    ) -> tuple[dict[pth.Path, pth.Path], tuple[pth.Path, ...]]:
        """Report no backup as confirmed present and all as uninspectable."""
        return {}, tuple(backups)

    monkeypatch.setattr(
        "benchmarks._archive_recovery.existing_backups",
        report_uninspectable,
    )
    monkeypatch.setattr(
        "benchmarks._archive_recovery.write_unresolved_manifest",
        record_unknown,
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

    assert seen, "the unresolved manifest must be written"
    assert output_dir / "c.json" in seen[0], (
        "a destination with an uninspectable backup must be in the manifest's "
        "unknown set, not only in the error text"
    )
    # The spy sees the argument; the file is what an operator reads. Read the
    # retained manifest back so a writer that drops `unknown` when `removals`
    # is non-empty cannot pass.
    retained = _single_staging_dir(output_dir)
    unresolved = json.loads(
        (retained / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert str(output_dir / "c.json") in unresolved["unknown"], (
        "the uninspectable destination must appear in the retained manifest's "
        f"unknown list; found {unresolved!r}"
    )
    assert str(output_dir / "a.json") in unresolved["removals"], (
        "the unremovable output must appear in the retained manifest's "
        f"removals list; found {unresolved!r}"
    )
