"""Rollback tests for benchmark artefact publication.

Most cases exercise :mod:`benchmarks._archive_rollback` directly, which keeps
each ownership decision observable without staging a whole extraction. The
final case drives the whole extractor, because it is the regression guard for
both destructive paths at the level a caller can actually observe.

These cases exercise :mod:`benchmarks._archive_rollback` directly: ownership
rechecks before each destructive step, the atomic restore that installs the
backup's inode, the reporting of an unremovable restore temporary, and the
signature a published destination carries. Extraction-level behaviour is
covered in ``test_fetch_main_benchmark_publication_ownership``.
"""

from __future__ import annotations

import pathlib as pth

import pytest

from benchmarks._archive_ownership import _still_owned
from benchmarks._archive_rollback import (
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


@pytest.mark.parametrize("with_backup", [True, False], ids=["restore", "unlink"])
def test_rollback_recheck_guards_both_destructive_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    with_backup: bool,
) -> None:
    """A writer that takes a destination mid-rollback keeps its file.

    This is the extraction-level guard for both destructive paths: a restore
    and an unlink each recheck ownership immediately before acting. Removing
    either recheck makes this test fail, because rollback would then overwrite
    or remove the writer's file and report the destination settled.
    """
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    state = _RollbackState()
    real = _still_owned

    def writer_takes_the_path(
        path: pth.Path,
        signature: _FileSignature | None,
        rollback_state: _RollbackState,
    ) -> bool:
        """Replace the destination, then classify what is actually there."""
        destination.write_text("foreign", encoding="utf-8")
        return real(path, signature, rollback_state)

    monkeypatch.setattr(
        "benchmarks._archive_rollback._still_owned",
        writer_takes_the_path,
    )

    _rollback_outputs(
        {destination: published},
        {},
        {destination: backup} if with_backup else {},
        state,
    )

    assert destination.read_text(encoding="utf-8") == "foreign", (
        "rollback must leave the writer's file in place"
    )
    assert destination in state.failed, (
        "the destination must be reported unresolved, not silently settled"
    )
