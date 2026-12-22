"""Manifest temporaries use the publication transaction's token source."""

from __future__ import annotations

import dataclasses as dc
import json
import pathlib as pth
import secrets
import typing as typ

import pytest

import benchmarks._archive_rollback as rollback
import benchmarks._artefact_member_staging as member_staging
from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_manifest_directory import open_manifest_directory
from benchmarks._archive_manifests import (
    ManifestTarget,
    UnresolvedDestinations,
    write_backup_manifest,
    write_unresolved_manifest,
)
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._archive_restore import _replace_entry as _real_replace_entry
from benchmarks._archive_state import _PublishRecord, _RecoveryContext
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import archive_limits, zip_bytes
from cuprum.unittests._benchmark_publication_hooks import fail_on, patch_install
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    capture_manifest_replacements,
    parent_descriptor,
)


@ANCHORED_ONLY
def test_manifest_writers_derive_temporary_names_from_injected_factory(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both manifest types use the same validated deterministic token source."""
    staging = tmp_path / "staging"
    (staging / "backup").mkdir(parents=True)
    token_lengths: list[int] = []
    replacements = capture_manifest_replacements(monkeypatch)

    def token_factory(length: int) -> str:
        """Return distinct deterministic values for manifest writes."""
        token_lengths.append(length)
        return f"manifest-{len(token_lengths)}"

    with (
        parent_descriptor(tmp_path) as output_fd,
        parent_descriptor(staging) as staging_fd,
        closing_descriptor(open_manifest_directory(staging_fd)) as manifest_fd,
    ):
        target = ManifestTarget(
            output_root=tmp_path,
            output_fd=output_fd,
            output_identity=identity(output_fd),
            token_factory=token_factory,
        )
        write_backup_manifest(
            {}, manifest_fd=manifest_fd, staging_fd=staging_fd, target=target
        )
        write_unresolved_manifest(
            manifest_fd=manifest_fd,
            staging_fd=staging_fd,
            target=target,
            outputs=UnresolvedDestinations(),
        )

    assert token_lengths == [8, 8], (
        "each manifest temporary requests a token with size eight"
    )
    assert replacements == [
        (".cuprum-manifest-1.manifest.json", "manifest.json"),
        (".cuprum-manifest-2.unresolved.json", "unresolved.json"),
    ], "each temporary name must contain the injected token"
    assert sorted(path.name for path in (staging / "backup").iterdir()) == [
        "manifest.json",
        "unresolved.json",
    ], "temporary entries must be renamed away after both writes"


@ANCHORED_ONLY
@pytest.mark.parametrize("token", ["", ".", "..", "nested/path"])
def test_manifest_writer_rejects_invalid_token_before_creating_temporary(
    tmp_path: pth.Path,
    token: str,
) -> None:
    """Unsafe token values fail before any manifest temporary is created."""
    staging = tmp_path / "staging"
    backup_dir = staging / "backup"
    backup_dir.mkdir(parents=True)
    with (
        parent_descriptor(tmp_path) as output_fd,
        parent_descriptor(staging) as staging_fd,
        closing_descriptor(open_manifest_directory(staging_fd)) as manifest_fd,
    ):
        target = ManifestTarget(
            output_root=tmp_path,
            output_fd=output_fd,
            output_identity=identity(output_fd),
            token_factory=lambda _length: token,
        )
        with pytest.raises(ValueError, match="non-component suffix"):
            write_backup_manifest(
                {}, manifest_fd=manifest_fd, staging_fd=staging_fd, target=target
            )
    assert not any(backup_dir.iterdir()), (
        "an invalid token must be rejected before creating a temporary"
    )


_REAL_OPEN_PAYLOAD = member_staging.open_payload_file


@dc.dataclass(slots=True)
class _TokenTrace:
    """Record generated names observed at the publication boundaries."""

    issued: list[str] = dc.field(default_factory=list)
    sizes: list[int] = dc.field(default_factory=list)
    payload_names: list[str] = dc.field(default_factory=list)
    restore_names: list[str] = dc.field(default_factory=list)
    manifests: list[tuple[str, str]] = dc.field(default_factory=list)

    def __call__(self, size: int) -> str:
        """Issue one distinct safe token and remember its requested size."""
        self.sizes.append(size)
        token = f"transaction-{len(self.issued) + 1}"
        self.issued.append(token)
        return token

    def reject_default(self, *_args: object, **_kwargs: object) -> typ.Never:
        """Reject any hidden call to the production randomness default."""
        msg = "manifest writer bypassed the transaction token source"
        raise AssertionError(msg)

    def capture_payload(self, parent_fd: int, name: str, *, mode: int) -> int:
        """Record a staged payload name before creating the file."""
        self.payload_names.append(name)
        return _REAL_OPEN_PAYLOAD(parent_fd, name, mode=mode)

    def fail_restore(
        self,
        parent_fd: int,
        source_name: str,
        destination: pth.Path,
    ) -> None:
        """Record the restore name and fail that replacement."""
        if destination.name == "a.json" and source_name.endswith(".restore"):
            self.restore_names.append(source_name)
            raise OSError("restore")
        _real_replace_entry(parent_fd, source_name, destination)


def _assert_generated_names_use_source(
    trace: _TokenTrace,
    staging: pth.Path,
    backup_manifest: dict[str, str],
) -> None:
    """Check every observed generated name matches its request from *trace*."""
    backup_tokens = [
        pth.Path(backup).name.removeprefix(".cuprum-").removesuffix(".backup")
        for backup in backup_manifest
    ]
    restore_tokens = [
        name.removeprefix(".cuprum-").removesuffix(".restore")
        for name in trace.restore_names
    ]
    manifest_tokens = [
        source.removeprefix(".cuprum-").split(".", maxsplit=1)[0]
        for source, _ in trace.manifests
    ]
    observed = {
        staging.name.removeprefix(".artefact-"),
        *trace.payload_names,
        *backup_tokens,
        *restore_tokens,
        *manifest_tokens,
    }
    assert observed == set(trace.issued), (
        "every generated staging, payload, backup, restore, and manifest name "
        "must come from the injected factory"
    )
    requested_sizes = dict(zip(trace.issued, trace.sizes, strict=True))
    assert all(
        requested_sizes[token] == 8 for token in observed - set(trace.payload_names)
    ), "staging, backup, restore, and manifest names must request size eight"
    assert all(requested_sizes[token] == 16 for token in trace.payload_names), (
        "payload names must request size sixteen"
    )


@ANCHORED_ONLY
def test_recovery_override_supplies_both_rollback_and_manifest_names(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An explicit recovery source replaces the context source throughout."""
    output = tmp_path / "output"
    staging = output / ".artefact-test"
    staging.mkdir(parents=True)
    rollback_sources: list[object] = []
    context_calls: list[int] = []
    override_calls: list[int] = []
    replacements = capture_manifest_replacements(monkeypatch)

    def context_factory(length: int) -> str:
        """Track any use of the context's source after an override."""
        context_calls.append(length)
        return "context-token"

    def override_factory(length: int) -> str:
        """Return the caller's recovery override token."""
        override_calls.append(length)
        return "override-token"

    def interrupt_rollback(rollback_pass: rollback._RollbackPass) -> None:
        """Capture the factory used for restore temporaries, then fail."""
        rollback_sources.append(rollback_pass.token_factory)
        raise OSError("interrupted")

    monkeypatch.setattr(rollback, "_rollback_outputs", interrupt_rollback)
    with (
        parent_descriptor(output) as output_fd,
        parent_descriptor(staging) as staging_fd,
    ):
        context = _RecoveryContext(
            staging_dir=staging,
            staging_fd=staging_fd,
            output_root=output,
            output_root_fd=output_fd,
            output_root_identity=identity(output_fd),
            cause=RuntimeError("publication failed"),
            token_factory=context_factory,
        )
        with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
            rollback.recover_publication(
                _PublishRecord(),
                context=context,
                token_factory=override_factory,
            )

    assert rollback_sources == [override_factory], (
        "restore temporaries must receive the explicit recovery override"
    )
    assert override_calls == [8], "the recovery manifest must use the override token"
    assert not context_calls, "the context source must not be mixed into recovery"
    assert replacements == [
        (".cuprum-override-token.manifest.json", "manifest.json")
    ], "the recovery manifest temporary must use the explicit override"


@ANCHORED_ONLY
def test_transaction_token_factory_names_all_publication_temporaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """One injected source names staging, payload, backup, restore, manifests."""
    output = tmp_path / "output"
    output.mkdir()
    (output / "a.json").write_text("original-a", encoding="utf-8")
    trace = _TokenTrace(
        manifests=capture_manifest_replacements(monkeypatch),
    )
    monkeypatch.setattr(secrets, "token_hex", trace.reject_default)
    monkeypatch.setattr(member_staging, "open_payload_file", trace.capture_payload)
    monkeypatch.setattr(rollback, "_replace_entry", trace.fail_restore)
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=zip_bytes({"a.json": b'{"new": true}', "b.json": b"b"}),
            output_dir=output,
            limits=archive_limits(),
            token_factory=trace,
        )

    staging_dirs = list(output.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "incomplete rollback must retain staging"
    staging = staging_dirs[0]
    backup_manifest = json.loads(
        (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
    )
    unresolved_manifest = json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert output / "a.json" in caught.value.unresolved, (
        "the failed restore must be reported for manual recovery"
    )
    assert list(backup_manifest.values()) == ["a.json"], (
        "the refreshed manifest must retain the failed destination's backup"
    )
    assert unresolved_manifest == {
        "removals": [],
        "unknown": [],
        "pending": [str(output / "a.json")],
    }, "the unresolved manifest must identify the failed restore"
    _assert_generated_names_use_source(trace, staging, backup_manifest)
    assert [destination for _, destination in trace.manifests] == [
        "manifest.json",
        "manifest.json",
        "unresolved.json",
    ], "publication and recovery must durably replace both manifest files"
