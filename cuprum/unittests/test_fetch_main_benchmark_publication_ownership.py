"""Regression tests for benchmark artefact publication ownership.

These cases pin the rejection of a destination changed after preparation, the
preservation of foreign symlinks, the requirement for a backup when one was
expected, and the reporting of outputs left unresolved by an interrupted
rollback.
"""

from __future__ import annotations

import json
import os
import pathlib as pth
import stat
import sys
import typing as typ

import pytest

from benchmarks._archive_commit import (
    _record_and_back_up as _real_record_and_back_up,
)
from benchmarks._archive_ownership import (
    _replace_path as _real_replace_path,
)
from benchmarks._archive_ownership import _still_owned
from benchmarks._archive_rollback import (
    RollbackIncompleteError,
    _collect_unlink_failure,
    _restore_backup,
    _rollback_outputs,
)
from benchmarks._archive_state import (
    _file_signature,
    _FileSignature,
    _PublishRecord,
    _RollbackState,
)
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    _retained_backup,
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import (
    InstallRequest,
    fail_on,
    patch_install,
    real_install,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_publication import StagedOutput


def _single_staging_dir(output_dir: pth.Path) -> pth.Path:
    """Return the one retained staging directory."""
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    return staging_dirs[0]


def _assert_preparation_mutation_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    mutate: cabc.Callable[[pth.Path], None],
    initial_mode: int | None = None,
) -> tuple[pth.Path, pth.Path]:
    """Prepare outputs, apply *mutate*, and require replacement to abort."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    if initial_mode is not None:
        existing.chmod(initial_mode)

    def prepare_then_mutate(
        outputs: cabc.Sequence[StagedOutput],
        record: _PublishRecord,
    ) -> None:
        """Back up the destinations, then let a writer change one of them."""
        _real_record_and_back_up(outputs, record)
        mutate(existing)

    monkeypatch.setattr(
        "benchmarks._archive_commit._record_and_back_up",
        prepare_then_mutate,
    )

    with pytest.raises(ValueError, match="changed after preparation"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert published_names(output_dir) == ["a.json"], (
        "prepared temporaries and backups must be removed"
    )
    return output_dir, existing


def test_destination_changed_after_preparation_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A destination changed after preparation aborts before replacement."""

    def write_foreign(path: pth.Path) -> None:
        """Replace the destination with foreign content."""
        path.write_text("foreign", encoding="utf-8")

    _, existing = _assert_preparation_mutation_rejected(
        monkeypatch,
        tmp_path,
        mutate=write_foreign,
    )

    assert existing.read_text(encoding="utf-8") == "foreign", (
        "the foreign replacement must be preserved"
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows does not preserve POSIX permission bits",
)
def test_destination_mode_change_after_preparation_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A mode change after preparation aborts before replacement."""
    _, existing = _assert_preparation_mutation_rejected(
        monkeypatch,
        tmp_path,
        mutate=lambda path: path.chmod(0o600),
        initial_mode=0o640,
    )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the content must be preserved when only the mode changed"
    )
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600, (
        "the foreign mode restriction must be preserved"
    )


def test_swapped_destination_during_backup_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup of a version swapped in during preparation is rejected."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    original = existing.stat()
    replacement = output_dir / "replacement.json"
    replacement.write_text("KEEP", encoding="utf-8")
    replacement.chmod(stat.S_IMODE(original.st_mode))
    os.utime(
        replacement,
        ns=(original.st_atime_ns, original.st_mtime_ns),
    )
    probe_link = output_dir / ".link-probe"
    try:
        os.link(existing, probe_link)
    except OSError:
        pytest.skip("hard links are unavailable on this filesystem")
    probe_link.unlink()
    real_link = os.link

    def swap_then_link(
        source: os.PathLike[str] | str,
        target: os.PathLike[str] | str,
        *,
        follow_symlinks: bool = True,
    ) -> None:
        """Swap in a same-size, same-time inode, then link it as the backup."""
        replacement.replace(existing)
        real_link(source, target, follow_symlinks=follow_symlinks)

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", swap_then_link)

    with pytest.raises(ValueError, match="while it was being backed up"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "KEEP", (
        "the swapped-in destination must be preserved"
    )
    assert published_names(output_dir) == ["a.json"], (
        "the rejected backup must be removed with the staging directory"
    )


def test_symlink_replacement_retains_backup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A foreign symlink at the destination is not overwritten by rollback."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    probe = output_dir / ".symlink-probe"
    try:
        probe.symlink_to(output_dir / "missing")
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")
    probe.unlink()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def publish_a_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Publish a.json, swap in a foreign symlink, then fail b.json."""
        if request.destination.name != "a.json":
            foreign = output_dir / "foreign.json"
            foreign.write_text("foreign", encoding="utf-8")
            existing.unlink()
            existing.symlink_to(foreign)
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, publish_a_then_fail)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.is_symlink(), "the foreign symlink must be preserved"
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    backup, _ = _retained_backup(staging_dirs[0])
    assert backup.read_text(encoding="utf-8") == "keep", (
        "the backup must be retained when ownership cannot be established"
    )


def test_missing_backup_aborts_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A destination that needed a backup cannot be replaced without one."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def skip_backup(destination: pth.Path, *, record: object) -> None:
        """Simulate the destination being absent when the backup was made."""
        del destination, record

    monkeypatch.setattr(
        "benchmarks._archive_commit._prepare_backup",
        skip_backup,
    )

    with pytest.raises(ValueError, match="backup missing"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the guarded destination must be left untouched"
    )
    assert published_names(output_dir) == ["a.json"], (
        "prepared temporaries must be removed"
    )


def test_interrupted_rollback_reports_pending_outputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupted rollback names the outputs it did not resolve."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def interrupt_rollback(*_args: object, **_kwargs: object) -> None:
        """Interrupt rollback before any destination is resolved."""
        raise KeyboardInterrupt

    patch_install(monkeypatch, fail_on("b.json"))
    monkeypatch.setattr(
        "benchmarks._archive_rollback._rollback_outputs",
        interrupt_rollback,
    )

    with pytest.raises(RollbackIncompleteError, match="unresolved:") as excinfo:
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert output_dir / "a.json" in excinfo.value.unresolved, (
        "the interrupted output must be named in the error"
    )
    staging = _single_staging_dir(output_dir)
    unresolved = json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert set(unresolved["pending"]) == {
        str(output_dir / "a.json"),
        str(output_dir / "b.json"),
    }, "the pending outputs must be recorded in the manifest"

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"


def test_revalidation_rejects_a_writer_that_moved_the_destination(
    tmp_path: pth.Path,
) -> None:
    """A destination changed after the ownership check is not overwritten."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    published = _file_signature(destination, follow_symlinks=False)
    assert published is not None, "the fixture must be inspectable"

    state = _RollbackState()
    assert _still_owned(destination, published, state), (
        "an unchanged destination must still be owned"
    )

    destination.write_text("foreign", encoding="utf-8")
    assert not _still_owned(destination, published, state), (
        "a destination another writer changed must not be claimed"
    )
    assert destination in state.failed, "the changed destination must be unresolved"
    assert state.failures, "the ownership loss must be recorded"
    assert destination.read_text(encoding="utf-8") == "foreign", (
        "the foreign content must be preserved"
    )


def test_revalidation_rejects_an_unremovable_foreign_symlink(
    tmp_path: pth.Path,
) -> None:
    """A symlink swapped in after the check is not treated as owned."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    published = _file_signature(destination, follow_symlinks=False)
    target = tmp_path / "target.json"
    target.write_text("foreign", encoding="utf-8")
    try:
        destination.unlink()
        destination.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")

    state = _RollbackState()
    assert not _still_owned(destination, published, state), (
        "a symlink must never match a regular-file signature"
    )
    assert destination.is_symlink(), "the symlink must be preserved"


def _write_a_and_signature(
    directory: pth.Path,
) -> tuple[pth.Path, _FileSignature]:
    """Create a destination, returning it with its published signature."""
    destination = directory / "a.json"
    destination.write_text("published", encoding="utf-8")
    signature = _file_signature(destination, follow_symlinks=False)
    assert signature is not None, "the fixture destination must be inspectable"
    return destination, signature


def test_restore_abandons_when_final_revalidation_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A restore that loses ownership before the rename installs nothing."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    state = _RollbackState()
    # The initial classification passed; the final recheck now fails, which is
    # what a writer racing the restore produces.
    monkeypatch.setattr(
        "benchmarks._archive_rollback._still_owned",
        lambda *_args, **_kwargs: False,
    )
    replaced: list[pth.Path] = []
    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_path",
        lambda source, target: replaced.append(target),
    )

    _restore_backup(destination, backup, published, state)

    assert not replaced, "the rename must not run once ownership is lost"
    assert destination.read_text(encoding="utf-8") == "published", (
        "the destination must be left as it was"
    )
    assert backup.exists(), "the backup must be retained for the operator"
    assert destination not in state.restored, (
        "an abandoned restore must not be recorded as restored"
    )


def test_unlink_abandons_when_final_revalidation_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A removal that loses ownership before the unlink removes nothing."""
    destination, published = _write_a_and_signature(tmp_path)
    state = _RollbackState()
    monkeypatch.setattr(
        "benchmarks._archive_rollback._still_owned",
        lambda *_args, **_kwargs: False,
    )

    _collect_unlink_failure(destination, published, state)

    assert destination.exists(), (
        "the destination must be preserved when the recheck fails"
    )
    assert destination.read_text(encoding="utf-8") == "published", (
        "its contents must be untouched"
    )


def test_backup_open_failure_still_cleans_up_its_temporary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup that cannot be opened still leaves no restore temporary."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    state = _RollbackState()
    real_open = pth.Path.open

    def refuse_backup_open(self: pth.Path, *args: object, **kwargs: object) -> object:
        """Refuse opening the backup, after the temporary already exists."""
        if self == backup:
            msg = "backup unreadable"
            raise OSError(msg)
        # The caller uses `Path.open("rb")`; forwarding the same args keeps the
        # real overload selection exactly as the production code performs it.
        return real_open(self, *args, **kwargs)  # ty: ignore[no-matching-overload] - forwards the caller's own mode

    monkeypatch.setattr(pth.Path, "open", refuse_backup_open)

    _restore_backup(destination, backup, published, state)

    assert state.failures, "the backup-open failure must be recorded"
    assert not list(tmp_path.glob(".cuprum-*.restore")), (
        "the temporary created before the backup open must be removed"
    )
    assert destination.read_text(encoding="utf-8") == "published", (
        "the destination must be untouched"
    )


def _run_rollback_with_racing_writer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    with_backup: bool,
) -> tuple[pth.Path, _RollbackState]:
    """Run `_rollback_outputs` while a writer takes the path mid-restore."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    state = _RollbackState()
    real_still_owned = _still_owned

    def writer_races(
        path: pth.Path,
        signature: _FileSignature | None,
        state: _RollbackState,
    ) -> bool:
        """Take the path, then let the real recheck classify what it finds."""
        destination.write_text("foreign", encoding="utf-8")
        return real_still_owned(path, signature, state)

    monkeypatch.setattr(
        "benchmarks._archive_rollback._still_owned",
        writer_races,
    )

    _rollback_outputs(
        {destination: published},
        {},
        {destination: backup} if with_backup else {},
        state,
    )
    return destination, state


@pytest.mark.parametrize("with_backup", [True, False], ids=["restore", "unlink"])
def test_rollback_reports_a_destination_a_writer_took_mid_operation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    with_backup: bool,
) -> None:
    """A writer that takes the path after classification keeps its file."""
    destination, state = _run_rollback_with_racing_writer(
        monkeypatch,
        tmp_path,
        with_backup=with_backup,
    )

    assert destination.read_text(encoding="utf-8") == "foreign", (
        "the foreign writer's file must survive rollback"
    )
    assert destination in state.failed, (
        "the destination must be reported unresolved, not silently settled"
    )
    assert destination not in state.restored, (
        "nothing was restored over the foreign file"
    )
    assert state.failures, "the lost ownership must be recorded as a failure"


def test_unremovable_restore_temporary_is_named_in_the_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A restore temporary that survives cleanup is named, not just counted."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    state = _RollbackState()
    real_unlink = pth.Path.unlink

    def refuse_restore_temp(
        self: pth.Path,
        *,
        missing_ok: bool = False,
    ) -> None:
        """Refuse to remove any restore temporary, and chmod cannot help."""
        if ".restore" in self.name:
            msg = "temporary is busy"
            raise OSError(msg)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(pth.Path, "unlink", refuse_restore_temp)
    monkeypatch.setattr(
        "benchmarks._archive_rollback._still_owned",
        lambda *_args, **_kwargs: False,
    )

    _restore_backup(destination, backup, published, state)

    messages = [str(failure) for failure in state.failures]
    assert any(".restore" in message for message in messages), (
        "the leftover restore temporary's path must appear in the report; "
        f"found {messages!r}"
    )


def test_rollback_restores_the_published_inode_not_the_backup_link(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Rollback restores a backup by an atomic rename, never in place.

    Restoring must publish the backup's content under a new directory entry.
    Unlinking the destination first and copying the backup into the vacated
    name would leave a window in which the destination is absent, and would
    mutate the destination's inode rather than replacing it.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    original_inode = existing.stat().st_ino
    renamed: list[tuple[str, str]] = []
    real_replace = _real_replace_path

    def record_restore(source: pth.Path, destination: pth.Path) -> None:
        """Record each restore, then perform the real atomic rename."""
        if ".restore" in source.name:
            renamed.append((source.name, destination.name))
        real_replace(source, destination)

    patch_install(monkeypatch, fail_on("b.json"))
    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_path",
        record_restore,
    )

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert renamed == [(renamed[0][0], "a.json")], (
        "the restore must rename a restore temporary onto the destination"
    )
    assert ".restore" in renamed[0][0], (
        "the source of the restore must be the restore temporary"
    )
    assert existing.read_text(encoding="utf-8") == "keep", (
        "the destination must hold the backed-up content again"
    )
    assert existing.stat().st_ino != original_inode, (
        "an atomic restore installs the backup's inode, not the destination's"
    )


def test_published_destination_is_owned_by_its_staged_signature(
    tmp_path: pth.Path,
) -> None:
    """A published destination carries the staged payload's signature.

    Ownership is inferred from that signature, so the record must describe the
    file the rename actually installed rather than the file it replaced.
    """
    staged = tmp_path / "staged"
    staged.write_text("payload", encoding="utf-8")
    destination = tmp_path / "a.json"
    destination.write_text("old", encoding="utf-8")
    staged_signature = _file_signature(staged)
    assert staged_signature is not None, "the staged fixture must be inspectable"
    record = _PublishRecord()
    record.staged[destination] = staged_signature
    record.expected[destination] = _file_signature(destination)

    # The publication rename moves the staged inode under the destination name.
    staged.replace(destination)

    assert _file_signature(destination) == record.staged[destination], (
        "the destination must carry exactly the recorded staged signature"
    )
    assert _file_signature(destination) != record.expected[destination], (
        "the signature recorded before publication must no longer match"
    )
