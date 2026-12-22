"""Extraction-level rollback race tests for benchmark artefact publication.

These tests drive the public extractor with a writer racing the ownership
recheck, verifying that both destructive rollback paths leave the writer's file
intact and report the destination unresolved while retaining staging.
"""

from __future__ import annotations

import json
import typing as typ

import pytest

import benchmarks._archive_ownership as ownership
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import (
    InstallRequest,
    patch_install,
    real_install,
)
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature


def _install_recheck_race(
    monkeypatch: pytest.MonkeyPatch,
    existing: pth.Path,
) -> None:
    """Install a publication failure and a writer racing a.json's recheck."""
    race = {"armed": False, "raced": False}
    real_signature = ownership.leaf_signature

    def publish_a_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Install a.json, then fail b.json with rollback armed."""
        if request.destination.name == "b.json":
            race["armed"] = True
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    def racing_signature(parent_fd: int, name: str) -> _FileSignature | None:
        """Let a writer take a.json just before its ownership recheck."""
        if not race["armed"]:
            return real_signature(parent_fd, name)
        if race["raced"] or name != existing.name:
            return real_signature(parent_fd, name)
        existing.write_text("foreign", encoding="utf-8")
        race["raced"] = True
        return real_signature(parent_fd, name)

    patch_install(monkeypatch, publish_a_then_fail)
    monkeypatch.setattr(ownership, "leaf_signature", racing_signature)


def _assert_retained_race_report(
    output_dir: pth.Path,
    existing: pth.Path,
    caught: pytest.ExceptionInfo[RollbackIncompleteError],
) -> None:
    """Assert the racing writer's file and reporting survive rollback."""
    assert existing.read_text(encoding="utf-8") == "foreign", (
        "rollback must leave the writer's file in place"
    )
    assert existing in caught.value.unresolved, (
        "the destination must be reported unresolved, not silently settled"
    )
    assert str(existing) in str(caught.value), (
        "the error report must name the unresolved destination"
    )
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "incomplete recovery must retain staging"
    unresolved = json.loads(
        (staging_dirs[0] / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert str(existing) in unresolved["pending"], (
        "the retained manifest must name the destination the writer took"
    )


@ANCHORED_ONLY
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
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    if with_backup:
        existing.write_text("keep", encoding="utf-8")
    _install_recheck_race(monkeypatch, existing)

    with pytest.raises(
        RollbackIncompleteError,
        match="rollback incomplete",
    ) as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    _assert_retained_race_report(output_dir, existing, caught)
