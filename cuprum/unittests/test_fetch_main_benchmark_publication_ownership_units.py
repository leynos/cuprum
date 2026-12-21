"""Ownership unit tests for benchmark artefact publication.

Rollback classifies a destination by its recorded signature before every
destructive step. These cases exercise the ownership query directly, including
foreign-content changes, inspection failures, unchanged files, symlink
substitutions, and the staged signature a published destination carries.
"""

from __future__ import annotations

import typing as typ

import pytest

import benchmarks._archive_ownership as ownership
from benchmarks._archive_ownership import _still_owned
from benchmarks._archive_publication import StagedOutput
from benchmarks._archive_state import _file_signature, _FileSignature, _PublishRecord
from benchmarks._artefact_member_staging import record_staged_signatures
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
    write_a_and_signature,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


@ANCHORED_ONLY
def test_revalidation_reports_a_writer_that_moved_the_destination(
    tmp_path: pth.Path,
) -> None:
    """A destination changed after the ownership check is not claimed."""
    destination, published = write_a_and_signature(tmp_path)

    with parent_descriptor(tmp_path) as parent_fd:
        owned = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
        assert owned.is_owned, "an unchanged destination must still be owned"
        assert owned.state == "owned", "matching signature must classify as owned"
        assert owned.error is None, "an owned recheck carries no failure"

        destination.write_text("foreign", encoding="utf-8")
        changed = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
    assert not changed.is_owned, (
        "a destination another writer changed must not be owned"
    )
    assert changed.state == "changed", "a moved destination must be reported changed"
    assert changed.error is not None, "the ownership loss must carry a failure"
    assert str(destination) in str(changed.error), (
        "the carried failure must name the destination"
    )
    assert destination.read_text(encoding="utf-8") == "foreign", (
        "the foreign content must be preserved"
    )


@ANCHORED_ONLY
def test_revalidation_reports_unknown_when_inspection_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An inspection failure returns the unknown outcome carrying its error."""
    destination, published = write_a_and_signature(tmp_path)
    failure = PermissionError("cannot inspect")

    def fail_signature(_parent_fd: int, _name: str) -> _FileSignature | None:
        """Fail the ownership signature read."""
        raise failure

    monkeypatch.setattr(ownership, "leaf_signature", fail_signature)

    with parent_descriptor(tmp_path) as parent_fd:
        outcome = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )

    assert outcome.state == "unknown", "a failed read must classify as unknown"
    assert not outcome.is_owned, "an uninspectable destination is not owned"
    assert outcome.error is failure, "the inspection error must be carried"


@ANCHORED_ONLY
def test_still_owned_is_a_query_that_leaves_the_filesystem_unchanged(
    tmp_path: pth.Path,
) -> None:
    """The ownership predicate performs no writes and mutates no state."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    before = destination.stat()
    content = destination.read_bytes()
    entries = sorted(tmp_path.iterdir())
    published = _file_signature(destination, follow_symlinks=False)

    with parent_descriptor(tmp_path) as parent_fd:
        owned = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
        changed = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=_FileSignature(-1, -1, -1, 0o600),
        )

    after = destination.stat()
    assert owned.is_owned, "the matching signature must classify as owned"
    assert changed.state == "changed", (
        "the mismatched signature must classify as changed"
    )
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    ), "the destination inode and metadata must not change"
    assert destination.read_bytes() == content, "the content must not change"
    assert sorted(tmp_path.iterdir()) == entries, "no file may be created or removed"


@ANCHORED_ONLY
def test_revalidation_rejects_an_unremovable_foreign_symlink(
    tmp_path: pth.Path,
) -> None:
    """A symlink swapped in after the check is not treated as owned."""
    destination, published = write_a_and_signature(tmp_path)
    target = tmp_path / "target.json"
    target.write_text("foreign", encoding="utf-8")
    try:
        destination.unlink()
        destination.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")

    with parent_descriptor(tmp_path) as parent_fd:
        outcome = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
    assert not outcome.is_owned, "a symlink must never match a regular-file signature"
    assert outcome.state == "changed", "a symlink substitution is a changed path"
    assert destination.is_symlink(), "the symlink must be preserved"


@ANCHORED_ONLY
def test_published_destination_is_owned_by_its_staged_signature(
    tmp_path: pth.Path,
) -> None:
    """A published destination carries the staged payload's signature.

    Ownership is inferred from that signature, so the record must describe the
    file the rename actually installed rather than the file it replaced.
    """
    payload_dir = tmp_path / "payload"
    payload_dir.mkdir()
    staged = payload_dir / "staged"
    staged.write_text("payload", encoding="utf-8")
    destination = tmp_path / "a.json"
    destination.write_text("old", encoding="utf-8")
    record = _PublishRecord()
    with parent_descriptor(payload_dir) as payload_fd:
        record_staged_signatures(
            [
                StagedOutput(
                    destination=destination,
                    payload_parts=("staged",),
                    staged_identity=(staged.stat().st_dev, staged.stat().st_ino),
                )
            ],
            payload_fd=payload_fd,
            record=record,
        )

    assert record.staged[destination] == _file_signature(staged), (
        "the staged record must capture the payload signature"
    )
    assert record.staged_identities[destination] == (
        staged.stat().st_dev,
        staged.stat().st_ino,
    ), "the staged record must capture the payload device and inode"
