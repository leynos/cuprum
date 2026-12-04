"""Regression tests for benchmark artefact publication recovery.

These cases pin the manifests retained when rollback cannot remove or inspect
a published output, the failure behaviour of the unresolved manifest, and the
rejection of a destination changed after preparation.
"""

from __future__ import annotations

import json
import pathlib as pth
import typing as typ

import pytest

from benchmarks._archive_publication import (
    RollbackIncompleteError,
    _PublishProgress,
)
from benchmarks._archive_publication import (
    _file_signature as _real_file_signature,
)
from benchmarks._archive_publication import (
    _prepare_outputs as _real_prepare_outputs,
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


def test_unremovable_new_output_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A published file that rollback cannot unlink is recorded for removal."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })
    real_unlink = pth.Path.unlink

    def fail_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
        """Refuse to remove the published new output."""
        if self.name == "a.json":
            msg = "cannot remove"
            raise OSError(msg)
        real_unlink(self, missing_ok=missing_ok)

    def flaky_replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail the second publication so rollback starts."""
        if destination.name == "b.json":
            msg = "publication failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    monkeypatch.setattr(pth.Path, "unlink", fail_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        flaky_replace,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    unresolved = json.loads(
        (staging_dirs[0] / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert unresolved == {
        "removals": [str(output_dir / "a.json")],
        "unknown": [],
    }, "the manifest must name the published file that still needs removal"
    assert (output_dir / "a.json").exists(), "the unremovable output must remain"


def test_unresolved_manifest_failure_still_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A manifest write failure still raises the incomplete-rollback error."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })
    real_unlink = pth.Path.unlink

    def fail_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
        """Refuse to remove the published new output."""
        if self.name == "a.json":
            msg = "cannot remove"
            raise OSError(msg)
        real_unlink(self, missing_ok=missing_ok)

    def flaky_replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail the second publication so rollback starts."""
        if destination.name == "b.json":
            msg = "publication failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    def fail_manifest(*_args: object, **_kwargs: object) -> None:
        """Fail the unresolved manifest write."""
        msg = "no space left"
        raise OSError(msg)

    monkeypatch.setattr(pth.Path, "unlink", fail_unlink)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        flaky_replace,
    )
    monkeypatch.setattr(
        "benchmarks._archive_manifests.write_unresolved_manifest",
        fail_manifest,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    assert (staging_dirs[0] / "backup" / "manifest.json").exists(), (
        "the backup manifest must survive a removals-manifest failure"
    )


def test_destination_changed_after_preparation_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A destination changed after preparation aborts before replacement."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def prepare_then_modify(
        outputs: cabc.Mapping[pth.Path, pth.Path],
        *,
        staging_dir: pth.Path,
        output_root: pth.Path,
        progress: _PublishProgress,
    ) -> None:
        """Prepare outputs, then let another writer change the destination."""
        _real_prepare_outputs(
            outputs,
            staging_dir=staging_dir,
            output_root=output_root,
            progress=progress,
        )
        existing.write_text("foreign", encoding="utf-8")

    monkeypatch.setattr(
        "benchmarks._archive_publication._prepare_outputs",
        prepare_then_modify,
    )

    with pytest.raises(ValueError, match="changed after preparation"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "foreign", (
        "the foreign replacement must be preserved"
    )
    assert [path.name for path in output_dir.iterdir()] == ["a.json"], (
        "prepared temporaries and backups must be removed"
    )


def test_unknown_destination_ownership_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A destination that cannot be inspected is recorded for the operator."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })
    state = {"rollback": False}
    published = output_dir / "a.json"

    def flaky_signature(path: pth.Path) -> tuple[int, int, int] | None:
        """Fail when inspecting the published output during rollback."""
        if path == published and state["rollback"]:
            msg = "signature unavailable"
            raise OSError(msg)
        return _real_file_signature(path)

    def flaky_replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail the second publication so rollback starts."""
        if destination.name == "b.json":
            state["rollback"] = True
            msg = "publication failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    monkeypatch.setattr(
        "benchmarks._archive_publication._file_signature",
        flaky_signature,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        flaky_replace,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    unresolved = json.loads(
        (staging_dirs[0] / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert unresolved == {"removals": [], "unknown": [str(published)]}, (
        "the manifest must record the uninspectable destination"
    )
