"""Backup cleanup rejects replaced entries and preserves active failures."""

from __future__ import annotations

import io
import os
import typing as typ

import pytest

from benchmarks._archive_backup_copy import (
    _BackupAttempt,
    _closing_sink,
    _discard_partial_backup,
)
from benchmarks._archive_fs import closing_descriptor
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import pathlib as pth


class _FailingSink(io.BytesIO):
    """Model a buffered sink whose final flush fails."""

    def close(self) -> None:
        """Raise the simulated flush failure."""
        super().close()
        message = "flush failed"
        raise OSError(message)


def test_sink_close_preserves_interruption() -> None:
    """The active interrupt keeps its identity and gains the flush detail."""
    interruption = KeyboardInterrupt("copy interrupted")
    with pytest.raises(KeyboardInterrupt) as caught, _closing_sink(_FailingSink()):
        raise interruption
    assert caught.value is interruption, "the original interrupt must propagate"
    assert "flush failed" in " ".join(interruption.__notes__), (
        "the close failure must remain visible on the interrupt"
    )


def test_sink_close_failure_propagates_after_success() -> None:
    """A close failure is reported when no copy failure is active."""
    with pytest.raises(OSError, match="flush failed"), _closing_sink(_FailingSink()):
        pass


@ANCHORED_ONLY
@pytest.mark.parametrize("replaced", [False, True])
def test_partial_backup_cleanup_checks_created_identity(
    tmp_path: pth.Path,
    *,
    replaced: bool,
) -> None:
    """A failed copy removes its own partial file and retains a replacement."""
    backup = tmp_path / "backup"
    backup.write_bytes(b"partial")
    with backup.open("rb") as original:
        status = os.fstat(original.fileno())
        expected = (status.st_dev, status.st_ino)
        if replaced:
            backup.unlink()
            backup.write_bytes(b"foreign")
        failure = OSError("copy failed")
        with closing_descriptor(os.open(tmp_path, os.O_RDONLY)) as parent_fd:
            attempt = _BackupAttempt(
                parent_fd,
                tmp_path / "destination",
                backup.name,
                backup,
                None,
                lambda: None,
            )
            _discard_partial_backup(attempt, failure, expected)
        assert backup.exists() == replaced, (
            "cleanup must remove only the inode created by this attempt"
        )
        if replaced:
            assert backup.read_bytes() == b"foreign", "foreign bytes must survive"
            assert "changed" in " ".join(failure.__notes__), (
                "the retained foreign entry must be reported"
            )


@ANCHORED_ONLY
@pytest.mark.parametrize("replace_destination", [False, True])
def test_replaced_link_backup_is_retained(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    replace_destination: bool,
) -> None:
    """Neither one nor two substituted names can transfer backup ownership."""
    from benchmarks._archive_recovery import RollbackIncompleteError
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import archive_limits, zip_bytes

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "a.json"
    destination.write_bytes(b"original")
    real_link = os.link
    planted: list[pth.Path] = []

    def replace_link(
        source: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Replace the newly linked backup before its validation."""
        real_link(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )
        backup = output_dir / target
        backup.unlink()
        if replace_destination:
            destination.unlink()
            destination.write_bytes(b"foreign")
            real_link(destination, backup)
        else:
            backup.write_bytes(b"foreign")
        planted.append(backup)

    monkeypatch.setattr(os, "link", replace_link)
    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=zip_bytes({"a.json": b"new"}),
            output_dir=output_dir,
            limits=archive_limits(),
        )
    assert planted, "the race must run after a real hard link was created"
    assert planted[0].read_bytes() == b"foreign", "foreign backup must survive"
    expected = b"foreign" if replace_destination else b"original"
    assert destination.read_bytes() == expected, (
        "publication must leave the destination"
    )
    assert destination in caught.value.unresolved, (
        "the rejected backup must be unresolved"
    )
    assert str(planted[0]) in str(caught.value), "the retained backup must be reported"
    assert isinstance(caught.value.__cause__, ValueError), (
        "the rejected backup validation must remain the originating failure"
    )
    assert "backup changed before validation" in str(caught.value.__cause__), (
        "the race must be rejected during backup validation"
    )
