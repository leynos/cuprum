"""Successful nested cleanup and grouped recovery-error reporting contracts."""

from __future__ import annotations

import typing as typ

import pytest

import benchmarks._archive_rollback_cleanup as rollback_cleanup
from benchmarks._archive_durability import finalize_recovery
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._archive_state import _PublishRecord, _RollbackState
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)
from cuprum.unittests.test_benchmark_rollback_directory_cleanup import (
    _cleanup_context,
    _path_identity,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


@ANCHORED_ONLY
@pytest.mark.parametrize("interrupted", [False, True])
def test_nested_cleanup_syncs_only_surviving_ancestors(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    interrupted: bool,
) -> None:
    """Removing both created ancestors completes without a missing-parent error."""
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    record = _PublishRecord(
        created={parent: _path_identity(parent), child: _path_identity(child)},
        created_parents={
            parent: _path_identity(tmp_path),
            child: _path_identity(parent),
        },
    )
    import benchmarks._archive_directory_cleanup as cleanup

    real_remove = cleanup._rmdir_owned_entry

    def remove_then_interrupt(
        parent_fd: int, name: str, expected: tuple[int, int]
    ) -> bool:
        """Interrupt after both created directory removals have completed."""
        removed = real_remove(parent_fd, name, expected)
        if interrupted and name == parent.name:
            raise KeyboardInterrupt
        return removed

    monkeypatch.setattr(cleanup, "_rmdir_owned_entry", remove_then_interrupt)
    failures: list[BaseException] = []
    with parent_descriptor(tmp_path) as descriptor:
        rollback_cleanup._clean_up_after_rollback(
            record, _cleanup_context(tmp_path, descriptor), failures
        )
    if interrupted:
        assert len(failures) == 1, "only the original interruption must be reported"
        assert isinstance(failures[0], KeyboardInterrupt), (
            "the interruption must survive"
        )
    else:
        assert not failures, (
            "successful nested removals must not report missing parents"
        )
    assert not parent.exists(), "both created directories must be removed"


@ANCHORED_ONLY
def test_grouped_cleanup_failure_keeps_child_details_and_cause(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public recovery error includes nested child notes and the original cause."""
    child = PermissionError("sync denied for /output/parent")
    child.add_note("descriptor could not be flushed")
    nested = ExceptionGroup("nested failures", [child])
    failures = [ExceptionGroup("directory sync failures", [nested])]
    monkeypatch.setattr(
        rollback_cleanup,
        "_clean_up_after_rollback",
        lambda _record, _context, errors: errors.extend(failures),
    )
    with parent_descriptor(tmp_path) as descriptor:
        context = _cleanup_context(tmp_path, descriptor)
        with pytest.raises(RollbackIncompleteError) as caught:
            finalize_recovery(_PublishRecord(), _RollbackState(), context)
    message = str(caught.value)
    assert "sync denied for /output/parent" in message, "the OS error must be visible"
    assert "descriptor could not be flushed" in message, "child notes must be visible"
    assert "nested failures" in message, "nested group context must remain visible"
    assert caught.value.__cause__ is context.cause, "the publication cause must survive"


def test_interrupted_removal_inspection_failure_is_reported(
    tmp_path: pth.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inaccessible parent is not mistaken for a completed directory removal."""
    import benchmarks._archive_directory_cleanup as cleanup

    failure = PermissionError("parent lookup denied")

    def deny_parent(*_args: object, **_kwargs: object) -> typ.Never:
        """Simulate a failed descriptor-relative parent lookup."""
        raise failure

    monkeypatch.setattr(cleanup, "open_existing_parent", deny_parent)
    result = cleanup.CreatedDirectoryRemoval()
    cleanup._record_interrupted_removal(result, tmp_path / "created", -1, tmp_path)
    assert result.removed == set(), "failed inspection must not establish absence"
    assert len(result.failures) == 1, "the lookup failure must be retained"
    assert result.failures[0][1].__cause__ is failure, (
        "the original lookup error must survive"
    )
    assert "parent lookup denied" in str(result.failures[0][1]), (
        "the recorded failure must identify the underlying OS error"
    )
