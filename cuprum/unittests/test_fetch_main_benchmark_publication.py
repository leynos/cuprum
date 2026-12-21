"""Regression tests for benchmark artefact publication.

These cases pin the successful replacement path, destination-local backups,
the bounded-copy fallback, permission preservation, and the guards that stop a
publication before it replaces an existing destination.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import sys
import typing as typ

import pytest

import benchmarks._archive_commit as commit_module
import benchmarks._archive_fs as archive_fs
from benchmarks._archive_preparation import (
    random_sibling_name as _real_random_sibling_name,
)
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
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_publication import StagedOutput
    from benchmarks._archive_state import _FileSignature

_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
@pytest.mark.parametrize(
    "order",
    [
        pytest.param(("a.json", ".cuprum-fixed.backup"), id="existing-first"),
        pytest.param((".cuprum-fixed.backup", "a.json"), id="planned-first"),
    ],
)
def test_published_member_survives_a_colliding_backup_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    order: tuple[str, str],
) -> None:
    """A planned destination is never allocated as another member's backup."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("old", encoding="utf-8")
    collided = output_dir / ".cuprum-fixed.backup"
    contents = {
        "a.json": b'{"new": true}',
        ".cuprum-fixed.backup": b"archived",
    }
    calls = 0
    real_random = _real_random_sibling_name

    def sibling_for_test(
        suffix: str,
        *,
        token_factory: cabc.Callable[[int], str] = secrets.token_hex,
    ) -> str:
        """Offer the planned destination first, then real random names."""
        nonlocal calls
        calls += 1
        if suffix == ".backup" and calls == 1:
            return collided.name
        return real_random(suffix, token_factory=token_factory)

    monkeypatch.setattr(
        "benchmarks._archive_preparation.random_sibling_name",
        sibling_for_test,
    )

    extract_artefact_archive(
        archive_bytes=_zip_bytes({name: contents[name] for name in order}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the existing member should be published"
    )
    assert collided.read_bytes() == b"archived", (
        "the member at the planned destination must survive cleanup"
    )
    assert published_names(output_dir) == sorted(order), (
        "only the two published members should remain"
    )


def _require_hard_links_supported(tmp_path: pth.Path) -> None:
    """Skip the calling test when the filesystem has no hard links."""
    source_probe = tmp_path / "source-probe"
    source_probe.write_text("probe", encoding="utf-8")
    link_probe = tmp_path / "link-probe"
    try:
        os.link(source_probe, link_probe)
    except OSError:
        pytest.skip("hard links are unavailable on this filesystem")
    link_probe.unlink()


def _record_link_and_copy(
    monkeypatch: pytest.MonkeyPatch,
    linked: list[tuple[str, str, int | None, int | None]],
    copies: list[int],
) -> None:
    """Route link and copy calls through recording wrappers."""
    real_link = os.link
    real_copy = shutil.copyfileobj

    def record_link(
        source: os.PathLike[str] | str,
        target: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Record the hard link and delegate to the real implementation."""
        linked.append((str(source), str(target), src_dir_fd, dst_dir_fd))
        real_link(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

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
        "benchmarks._archive_backup_copy.shutil.copyfileobj",
        record_copy,
    )


@_ANCHORED_ONLY
def test_existing_destination_is_preserved_without_copying(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Backups hard-link the existing destination instead of copying it."""
    _require_hard_links_supported(tmp_path)
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({"a.json": b'{"new": true}'})
    linked: list[tuple[str, str, int | None, int | None]] = []
    copies: list[int] = []
    _record_link_and_copy(monkeypatch, linked, copies)

    extract_artefact_archive(
        archive_bytes=archive_bytes,
        output_dir=output_dir,
        limits=_limits(),
    )

    assert len(linked) == 1, "the existing file should be preserved by one link"
    source, target, src_dir_fd, dst_dir_fd = linked[0]
    assert source == existing.name, (
        "the hard link source should be the destination basename"
    )
    assert target.endswith(".backup"), "the hard link target should be the backup"
    assert src_dir_fd is not None, (
        "the backup link source must be anchored to a parent descriptor"
    )
    assert dst_dir_fd is not None, (
        "the backup link target must be anchored to a parent descriptor"
    )
    assert not copies, (
        "the staged payload is renamed, not copied, and the backup is a hard "
        "link, so publication copies nothing"
    )


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
def test_signature_failure_before_publish_preserves_existing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A staged-signature failure aborts before replacing the destination."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def refuse_staged_observation(
        *_args: object,
        **_kwargs: object,
    ) -> tuple[_FileSignature, tuple[int, int]]:
        """Fail when inspecting a staged payload."""
        msg = "signature unavailable"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._artefact_member_staging._staged_observation",
        refuse_staged_observation,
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


@_ANCHORED_ONLY
def test_failure_during_mode_application_restores_backup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failure while applying the mode rolls back an earlier replacement."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first = output_dir / "a.json"
    first.write_text("keep-a", encoding="utf-8")
    first.chmod(0o640)
    second = output_dir / "b.json"
    second.write_text("keep-b", encoding="utf-8")
    real_apply = commit_module._apply_staged_mode

    def fail_on_second(
        output: StagedOutput,
        *,
        payload_fd: int,
        previous: _FileSignature | None,
        expected_identity: tuple[int, int],
    ) -> _FileSignature:
        """Interrupt the mode application for the second destination."""
        if output.destination.name == "b.json":
            raise KeyboardInterrupt
        return real_apply(
            output,
            payload_fd=payload_fd,
            previous=previous,
            expected_identity=expected_identity,
        )

    monkeypatch.setattr(
        commit_module,
        "_apply_staged_mode",
        fail_on_second,
    )

    with pytest.raises(KeyboardInterrupt):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert first.read_text(encoding="utf-8") == "keep-a", (
        "rollback must restore the first destination's backup"
    )
    assert second.read_text(encoding="utf-8") == "keep-b", (
        "the destination whose mode application failed must be untouched"
    )
    assert stat.S_IMODE(first.stat().st_mode) == 0o640, (
        "the restored backup must keep its recorded permissions"
    )
    assert not list(output_dir.glob(".artefact-*")), (
        "a completed rollback must remove the staging directory"
    )
    assert published_names(output_dir) == ["a.json", "b.json"], (
        "no backup or temporary may remain after rollback"
    )


@_ANCHORED_ONLY
def test_staged_replacement_after_mode_application_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The install boundary rejects a staged inode swapped after mode setup."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first = output_dir / "a.json"
    first.write_text("keep-a", encoding="utf-8")
    second = output_dir / "b.json"
    second.write_text("keep-b", encoding="utf-8")
    real_apply = commit_module._apply_staged_mode
    swapped = False

    def replace_staged_after_mode(
        output: StagedOutput,
        *,
        payload_fd: int,
        previous: _FileSignature | None,
        expected_identity: tuple[int, int],
    ) -> _FileSignature:
        """Replace the second staged entry after mode verification returns."""
        nonlocal swapped
        signature = real_apply(
            output,
            payload_fd=payload_fd,
            previous=previous,
            expected_identity=expected_identity,
        )
        if output.destination.name == "b.json":
            name = output.payload_parts[-1]
            os.rename(
                name,
                f"{name}.replaced",
                src_dir_fd=payload_fd,
                dst_dir_fd=payload_fd,
            )
            descriptor = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=payload_fd,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as replacement:
                replacement.write("foreign")
            swapped = True
        return signature

    monkeypatch.setattr(commit_module, "_apply_staged_mode", replace_staged_after_mode)

    with pytest.raises(ValueError, match="staged payload changed before installation"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b"new-a", "b.json": b"new-b"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert swapped, "the staged entry must be replaced after mode application"
    assert first.read_text(encoding="utf-8") == "keep-a", (
        "an earlier published destination must be restored after the swap is rejected"
    )
    assert second.read_text(encoding="utf-8") == "keep-b", (
        "the destination with a substituted staged payload must remain untouched"
    )


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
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
        "benchmarks._archive_backup_copy.shutil.copyfileobj",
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


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="path length limits differ on Windows",
)
def test_extract_accepts_a_long_member_name(tmp_path: pth.Path) -> None:
    """Temporary sibling names stay short for a long destination name."""
    name = "a" * 240
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / name
    existing.write_text("old", encoding="utf-8")
    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({name: b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == [name], (
        "the long-named member should be published"
    )
    assert existing.read_bytes() == b"{}", (
        "extraction should replace the long-named destination's contents"
    )
    assert published_names(output_dir) == [name], (
        "the backup for the long-named destination must be removed"
    )
