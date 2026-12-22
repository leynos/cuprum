"""Extraction-level tests for benchmark artefact publication ownership.

These cases drive the whole extractor: a destination changed after preparation,
a foreign symlink, a missing backup, and an interrupted rollback are all
observed through ``extract_artefact_archive``. The unit-level rollback helpers
and ownership rechecks are tested in
``test_fetch_main_benchmark_publication_rollback_units``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import typing as typ

import pytest

from benchmarks._archive_commit import (
    _record_and_back_up as _real_record_and_back_up,
)
from benchmarks._archive_rollback import RollbackIncompleteError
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
    import pathlib as pth

    from benchmarks._archive_commit import Publication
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
        publication: Publication,
    ) -> None:
        """Back up the destinations, then let a writer change one of them."""
        _real_record_and_back_up(outputs, publication)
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
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Swap in a same-size, same-time inode, then link it as the backup."""
        replacement.replace(existing)
        real_link(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", swap_then_link)

    with pytest.raises(RollbackIncompleteError, match="unresolved:") as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "KEEP", (
        "the swapped-in destination must be preserved"
    )
    cause = caught.value.__cause__
    assert isinstance(cause, ValueError), "the backup rejection must survive"
    assert "backup changed before validation" in str(cause), "reject the foreign inode"
    (backup,) = output_dir.glob(".cuprum-*.backup")
    assert backup.samefile(existing), "cleanup must leave the unverified link intact"
    assert str(existing) in str(caught.value), "report the unresolved destination"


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

    def skip_backup(*_args: object, **_kwargs: object) -> None:
        """Simulate the destination being absent when the backup was made."""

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
