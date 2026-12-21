"""Caller-owned diagnostics survive disposal retry and bookkeeping interruption."""

from __future__ import annotations

import json
import typing as typ

import pytest

import benchmarks._archive_cleanup as cleanup
import benchmarks._archive_directory_cleanup as directory_cleanup
import benchmarks._archive_disposal as disposal
import benchmarks._archive_durability as durability
import benchmarks._archive_rollback_cleanup as rollback_cleanup
from benchmarks._archive_recovery import RollbackIncompleteError
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY
from cuprum.unittests.test_benchmark_rollback_directory_cleanup import _path_identity
from cuprum.unittests.test_benchmark_settled_disposal_interruption import (
    _settled_disposal_case,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import _BackupOwner
    from cuprum.unittests.test_benchmark_settled_disposal_interruption import (
        _SettledDisposalCase,
    )


def _assert_failure_details(
    error: RollbackIncompleteError, details: tuple[str, ...]
) -> None:
    """Require the original error and its context in one recovery report entry."""
    assert any(
        all(detail in failure for detail in details) for failure in error.failures
    ), "one report entry must retain the original failure and all its context"


def _assert_manifest(case: _SettledDisposalCase, expected: dict[str, str]) -> None:
    """Check every association in the refreshed recovery manifest."""
    path = case.context.staging_dir / "backup" / "manifest.json"
    assert json.loads(path.read_text(encoding="utf-8")) == expected, (
        "the manifest must retain exactly the expected backup-to-destination pairs"
    )


def _patch_disposal_retry(
    monkeypatch: pytest.MonkeyPatch,
    case: _SettledDisposalCase,
    outcome: str,
) -> tuple[Exception, BaseException, list[pth.Path]]:
    """Refuse the durable backup, then apply the selected final retry failure."""
    refusal = cleanup._refused_backup(
        case.second_backup, "early unlink refused", case.permission_error
    )
    retry_error = {
        "interrupt": KeyboardInterrupt("retry stopped before refused backup"),
        "same": refusal,
        "distinct": PermissionError("a different retry failure"),
    }[outcome]
    attempts: list[pth.Path] = []
    real_discard = cleanup.discard_backup

    def dispose(
        backup: pth.Path,
        *,
        owner: _BackupOwner,
        output_fd: int,
        output_root: pth.Path,
    ) -> bool:
        """Refuse once, then either interrupt before retry or fail that retry."""
        attempts.append(backup)
        if len(attempts) == 1:
            raise refusal
        if outcome == "interrupt" or backup == case.second_backup:
            raise retry_error
        return real_discard(
            backup, owner=owner, output_fd=output_fd, output_root=output_root
        )

    monkeypatch.setattr(cleanup, "discard_backup", dispose)
    return refusal, retry_error, attempts


@ANCHORED_ONLY
@pytest.mark.parametrize("outcome", ["interrupt", "same", "distinct"])
def test_early_refusal_survives_failed_or_interrupted_cleanup_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    outcome: str,
) -> None:
    """Deferred diagnostics remain until retry succeeds or reports the refusal."""
    with _settled_disposal_case(tmp_path) as case:
        case.state.restored.add(case.second_destination)
        case.state.synced.add(case.context.output_root)
        refusal, retry_error, attempts = _patch_disposal_retry(
            monkeypatch, case, outcome
        )
        with pytest.raises(RollbackIncompleteError) as caught:
            durability.finalize_recovery(case.record, case.state, case.context)

    assert attempts[:2] == [case.second_backup, case.first_backup], (
        "final cleanup must visit the other backup before the deferred refusal"
    )
    assert sum(failure is refusal for failure in case.state.failures) == 1, (
        "the same refusal instance must be reported exactly once"
    )
    assert retry_error in case.state.failures, (
        "a distinct retry error must also survive"
    )
    assert refusal.__cause__ is case.permission_error, "the original cause must remain"
    assert caught.value.__cause__ is case.context.cause, "publication cause must remain"
    _assert_failure_details(
        caught.value,
        (
            str(case.second_destination),
            str(case.second_backup),
            "PermissionError",
            "first backup parent denied",
            "injected parent lookup note",
        ),
    )
    expected = {str(case.second_backup): case.second_destination.name}
    if outcome == "interrupt":
        assert attempts == [case.second_backup, case.first_backup], (
            "the final cleanup must interrupt before retrying the early refusal"
        )
        expected[str(case.first_backup)] = case.first_destination.name
    _assert_manifest(case, expected)
    assert case.second_backup.read_bytes() == b"second backup", (
        "refused backup must remain"
    )


def _patch_cleanup_bookkeeping(
    monkeypatch: pytest.MonkeyPatch,
    case: _SettledDisposalCase,
    *,
    interrupt_removal: bool,
) -> tuple[KeyboardInterrupt, KeyboardInterrupt]:
    """Inject errors around real backup disposal and created-directory removal."""
    child = case.context.output_root / "created"
    child.mkdir()
    case.record.created[child] = _path_identity(child)
    case.record.created_parents[child] = _path_identity(child.parent)
    real_discard = cleanup.discard_backup

    def refuse_first(
        backup: pth.Path,
        *,
        owner: _BackupOwner,
        output_fd: int,
        output_root: pth.Path,
    ) -> bool:
        """Retain the first backup and really remove the second one."""
        if backup == case.first_backup:
            raise case.permission_error
        return real_discard(
            backup, owner=owner, output_fd=output_fd, output_root=output_root
        )

    interruption = KeyboardInterrupt("parent identity bookkeeping interrupted")

    def interrupt_parent_mapping(*_args: object) -> dict[pth.Path, tuple[int, int]]:
        """Interrupt after completed disposal and directory removal."""
        raise interruption

    removal_interrupt = KeyboardInterrupt("directory removal interrupted")
    real_remove = directory_cleanup._rmdir_owned_entry

    def remove_then_interrupt(
        parent_fd: int, name: str, expected: tuple[int, int]
    ) -> bool:
        """Remove the created directory before interrupting its bookkeeping."""
        real_remove(parent_fd, name, expected)
        raise removal_interrupt

    monkeypatch.setattr(cleanup, "discard_backup", refuse_first)
    monkeypatch.setattr(
        rollback_cleanup, "_removed_parent_identities", interrupt_parent_mapping
    )
    if interrupt_removal:
        monkeypatch.setattr(
            directory_cleanup, "_rmdir_owned_entry", remove_then_interrupt
        )
    return interruption, removal_interrupt


@ANCHORED_ONLY
@pytest.mark.parametrize("interrupt_removal", [False, True])
def test_cleanup_failures_survive_parent_identity_bookkeeping_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    interrupt_removal: bool,
) -> None:
    """Caller state retains disposal and removal failures before parent mapping."""
    with _settled_disposal_case(tmp_path) as case:
        interruption, removal_interrupt = _patch_cleanup_bookkeeping(
            monkeypatch,
            case,
            interrupt_removal=interrupt_removal,
        )
        with pytest.raises(RollbackIncompleteError) as caught:
            durability.finalize_recovery(case.record, case.state, case.context)

    assert case.permission_error in case.state.failures, (
        "earlier disposal error must remain"
    )
    assert interruption in case.state.failures, "bookkeeping interruption must remain"
    assert caught.value.__cause__ is case.context.cause, "publication cause must remain"
    _assert_failure_details(
        caught.value,
        (
            str(case.first_destination),
            str(case.first_backup),
            "PermissionError",
            "first backup parent denied",
            "injected parent lookup note",
        ),
    )
    assert not (case.context.output_root / "created").exists(), (
        "removal must finish first"
    )
    assert not case.second_backup.exists(), "successful backup disposal must finish"
    _assert_manifest(case, {str(case.first_backup): case.first_destination.name})
    if interrupt_removal:
        assert removal_interrupt in case.state.failures, (
            "the earlier removal interruption must survive later bookkeeping"
        )


@ANCHORED_ONLY
def test_early_disposal_diagnostics_survive_success_bookkeeping_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Forgetting a later removed backup cannot drop an earlier refusal."""
    with _settled_disposal_case(tmp_path) as case:
        case.state.restored.update({case.first_destination, case.second_destination})
        case.state.synced.add(case.context.output_root)
        refusal = cleanup._refused_backup(
            case.first_backup, "unlink refused", case.permission_error
        )
        real_discard = cleanup.discard_backup

        def refuse_first(
            backup: pth.Path,
            *,
            owner: _BackupOwner,
            output_fd: int,
            output_root: pth.Path,
        ) -> bool:
            """Retain the first backup and remove the second one."""
            if backup == case.first_backup:
                raise refusal
            return real_discard(
                backup, owner=owner, output_fd=output_fd, output_root=output_root
            )

        interruption = KeyboardInterrupt("backup bookkeeping interrupted")

        def interrupt_forget(*_args: object) -> None:
            """Interrupt after removal before updating backup bookkeeping."""
            raise interruption

        monkeypatch.setattr(cleanup, "discard_backup", refuse_first)
        monkeypatch.setattr(disposal, "_forget_backup", interrupt_forget)
        with pytest.raises(RollbackIncompleteError) as caught:
            durability.finalize_recovery(case.record, case.state, case.context)

    assert refusal in case.state.failures, (
        "the earlier refusal must survive bookkeeping"
    )
    assert interruption in case.state.failures, "the original interrupt must survive"
    assert not case.second_backup.exists(), "the later backup must really be removed"
    _assert_failure_details(
        caught.value,
        (
            str(case.first_destination),
            str(case.first_backup),
            "PermissionError",
            "first backup parent denied",
            "injected parent lookup note",
        ),
    )
    _assert_manifest(case, {str(case.first_backup): case.first_destination.name})
