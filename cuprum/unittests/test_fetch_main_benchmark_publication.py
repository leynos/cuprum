"""Regression tests for benchmark artefact publication.

These cases pin the successful replacement path, destination-local backups,
the bounded-copy fallback, permission preservation, and the guards that stop a
publication before it replaces an existing destination.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import typing as typ

import pytest

from benchmarks._archive_preparation import _sibling_path as _real_sibling_path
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
    InstallRequest,
    patch_install,
    real_install,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature


def test_publication_failure_preserves_existing_file(tmp_path: pth.Path) -> None:
    """A directory destination is rejected before any file is published."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    (output_dir / "nested").mkdir()
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "nested": b"not-a-directory",
    })

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "publication must not replace a file before all destinations are valid"
    )
    assert published_names(output_dir) == [
        "a.json",
        "nested",
    ], "staging must be removed and the existing entries preserved"


def test_staging_payloads_do_not_collide_with_backups(
    tmp_path: pth.Path,
) -> None:
    """An archive member named like a backup still publishes its payload."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("old", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        ".backup-0": b"archived",
    })

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=_limits(),
    )

    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the archive payload should replace the existing file"
    )
    assert (output_dir / ".backup-0").read_bytes() == b"archived", (
        "the archived payload must not be replaced by the backup copy"
    )
    assert [path.name for path in extracted] == ["a.json", ".backup-0"], (
        "extraction should report the published destinations in archive order"
    )


def test_published_member_survives_a_colliding_backup_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Cleanup must not delete a member that reused a backup's path."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("old", encoding="utf-8")
    collided = output_dir / ".cuprum-fixed.backup"

    def sibling_for_test(destination: pth.Path, suffix: str) -> pth.Path:
        """Force a.json's backup onto another member's destination."""
        if suffix == ".backup" and destination.name == "a.json":
            return collided
        return _real_sibling_path(destination, suffix)

    monkeypatch.setattr(
        "benchmarks._archive_preparation._sibling_path",
        sibling_for_test,
    )

    extract_artefact_archive(
        archive_bytes=_zip_bytes({
            "a.json": b'{"new": true}',
            ".cuprum-fixed.backup": b"archived",
        }),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the first member should be published"
    )
    assert collided.read_bytes() == b"archived", (
        "the member published at the backup path must survive cleanup"
    )
    assert published_names(output_dir) == [
        ".cuprum-fixed.backup",
        "a.json",
    ], "only the two published members should remain"


def test_existing_destination_is_preserved_without_copying(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Backups hard-link the existing destination instead of copying it."""
    source_probe = tmp_path / "source-probe"
    source_probe.write_text("probe", encoding="utf-8")
    link_probe = tmp_path / "link-probe"
    try:
        os.link(source_probe, link_probe)
    except OSError:
        pytest.skip("hard links are unavailable on this filesystem")
    link_probe.unlink()
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({"a.json": b'{"new": true}'})
    linked: list[tuple[str, str]] = []
    copies: list[int] = []
    real_link = os.link
    real_copy = shutil.copyfileobj

    def record_link(
        source: os.PathLike[str] | str,
        target: os.PathLike[str] | str,
        *,
        follow_symlinks: bool = True,
    ) -> None:
        """Record the hard link and delegate to the real implementation."""
        linked.append((str(source), str(target)))
        real_link(source, target, follow_symlinks=follow_symlinks)

    def record_copy(
        source: typ.IO[bytes],
        sink: typ.IO[bytes],
        length: int = 0,
    ) -> None:
        """Record a copy and delegate to the real implementation."""
        copies.append(length)
        real_copy(source, sink, length)

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", record_link)
    monkeypatch.setattr(
        "benchmarks._archive_preparation.shutil.copyfileobj",
        record_copy,
    )

    extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [source for source, _ in linked] == [str(existing)], (
        "the existing file should be preserved by a hard link"
    )
    assert not copies, (
        "the staged payload is renamed, not copied, and the backup is a hard "
        "link, so publication copies nothing"
    )


def test_extract_replaces_an_existing_destination_on_success(
    tmp_path: pth.Path,
) -> None:
    """A successful extraction publishes over an existing destination."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "main-plan.json"
    existing.write_text('{"old": true}', encoding="utf-8")
    archive_bytes = _zip_bytes({"main-plan.json": b'{"new": true}'})

    extracted = extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == ["main-plan.json"], (
        "extraction should report the published destination"
    )
    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the staged file should replace the existing destination"
    )
    assert published_names(output_dir) == ["main-plan.json"], (
        "a successful publication must leave no temporary or backup behind"
    )


def test_signature_failure_before_publish_preserves_existing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A staged-signature failure aborts before replacing the destination."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def refuse_staged_signature(*_args: object, **_kwargs: object) -> _FileSignature:
        """Fail when inspecting a staged payload."""
        msg = "signature unavailable"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._artefact_member_staging._staged_signature",
        refuse_staged_signature,
    )

    with pytest.raises(OSError, match="signature unavailable"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "a failed staged-signature lookup must leave the existing file untouched"
    )
    assert published_names(output_dir) == ["a.json"], (
        "the staging directory must be removed"
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows chmod only toggles the read-only flag",
)
def test_refresh_preserves_existing_permissions(tmp_path: pth.Path) -> None:
    """A refreshed baseline keeps its restricted permission bits."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("old", encoding="utf-8")
    existing.chmod(0o600)

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert stat.S_IMODE(existing.stat().st_mode) == 0o600, (
        "publication should preserve the existing destination's permissions"
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows does not preserve POSIX permission bits",
)
def test_new_destination_keeps_the_staged_payload_mode(tmp_path: pth.Path) -> None:
    """A new destination keeps the staged payload's umask-derived mode."""
    probe = tmp_path / "probe"
    probe.write_bytes(b"")
    expected_mode = stat.S_IMODE(probe.stat().st_mode)

    published = extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
        output_dir=tmp_path / "output",
        limits=_limits(),
    )

    assert stat.S_IMODE(published[0].stat().st_mode) == expected_mode, (
        "a new destination should not narrow the staged payload's permissions"
    )


def test_publication_falls_back_to_copy_without_hard_links(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A filesystem without hard links still backs up existing files."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    copies: list[int] = []
    real_copy = shutil.copyfileobj

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Report that hard links are unsupported."""
        msg = "hard links unsupported"
        raise OSError(msg)

    def record_copy(
        source: typ.IO[bytes],
        sink: typ.IO[bytes],
        length: int = 0,
    ) -> None:
        """Record the chunk bound and delegate to the real copy."""
        copies.append(length)
        real_copy(source, sink, length)

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)
    monkeypatch.setattr(
        "benchmarks._archive_preparation.shutil.copyfileobj",
        record_copy,
    )

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert copies == [64 * 1024], (
        "the copied backup must use a bounded 64 KiB chunk; the staged payload "
        "is renamed rather than copied"
    )
    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the destination should hold the new content"
    )
    assert published_names(output_dir) == ["a.json"], (
        "the copied backup must be removed after successful publication"
    )


def test_system_exit_during_publication_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A non-OSError failure still rolls back published destinations."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def exit_while_publishing(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Exit while publishing the second member."""
        if request.destination.name == "b.json":
            raise SystemExit(1)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, exit_while_publishing)

    with pytest.raises(SystemExit):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "SystemExit should not skip the rollback of earlier destinations"
    )
    assert not list(output_dir.glob(".artefact-*")), (
        "a completed rollback should remove the staging directory"
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="path length limits differ on Windows",
)
def test_extract_accepts_a_long_member_name(tmp_path: pth.Path) -> None:
    """Temporary sibling names stay short for a long destination name."""
    name = "a" * 240
    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({name: b"{}"}),
        output_dir=tmp_path / "output",
        limits=_limits(),
    )

    assert [path.name for path in extracted] == [name], (
        "the long-named member should be published"
    )
