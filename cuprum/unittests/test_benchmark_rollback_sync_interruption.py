"""Rollback cleanup retains earlier sync diagnostics across interruption."""

from __future__ import annotations

import typing as typ

import pytest

import benchmarks._archive_durability as durability
import benchmarks._archive_sync as archive_sync
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._archive_state import _RollbackState
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)
from cuprum.unittests.test_benchmark_rollback_directory_cleanup import (
    _cleanup_context,
    _seed_nested_directories,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


@ANCHORED_ONLY
def test_rollback_sync_interrupt_retains_previous_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Finalization keeps the original interrupt and prior parent-sync failure."""
    record, first_directory, second_directory = _seed_nested_directories(tmp_path)
    interruption = KeyboardInterrupt("sync interrupted")
    attempts: list[pth.Path] = []

    def fail_then_interrupt(
        _root_fd: int,
        _parts: cabc.Sequence[str],
        *,
        expected: tuple[int, int],
        directory: pth.Path,
    ) -> None:
        """Refuse the first parent sync, then raise the original interruption."""
        del expected
        attempts.append(directory)
        if len(attempts) == 1:
            failure = PermissionError(f"parent sync denied: {directory}")
            failure.add_note("earlier sync diagnostic")
            raise failure
        raise interruption

    monkeypatch.setattr(archive_sync, "_sync_verified_directory", fail_then_interrupt)
    with parent_descriptor(tmp_path) as root_fd:
        context = _cleanup_context(tmp_path, root_fd)
        state = _RollbackState()
        with pytest.raises(RollbackIncompleteError) as caught:
            durability.finalize_recovery(record, state, context)

    assert len(attempts) == 2, "the interruption must follow a failed parent sync"
    assert state.failures == [interruption], (
        "cleanup must retain the original interrupt without a group wrapper"
    )
    assert caught.value.__cause__ is context.cause, (
        "the original publication cause must remain the recovery error cause"
    )
    assert any(
        "KeyboardInterrupt" in failure
        and "PermissionError" in failure
        and str(attempts[0]) in failure
        and "earlier sync diagnostic" in failure
        for failure in caught.value.failures
    ), "the final report must retain the earlier error, path, note, and interrupt"
    assert not first_directory.exists(), (
        "the first removal must finish before the interrupted parent sync"
    )
    assert not second_directory.exists(), (
        "the second removal must finish before the interrupted parent sync"
    )
