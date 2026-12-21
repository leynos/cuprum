"""Settled-backup diagnostics survive an interrupted disposal pass."""

from __future__ import annotations

import dataclasses as dc
import json
import logging
import typing as typ
from contextlib import AbstractContextManager, contextmanager

import pytest

import benchmarks._archive_cleanup as cleanup
import benchmarks._archive_disposal as disposal
import benchmarks._archive_durability as durability
from benchmarks._archive_fs import identity
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._archive_state import (
    _PublishRecord,
    _RecoveryContext,
    _RollbackState,
    _signature_of,
)
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


@dc.dataclass(frozen=True, slots=True)
class _BackupPaths:
    """Paths used by the two-backup interruption scenario."""

    output_root: pth.Path
    staging_dir: pth.Path
    first_destination: pth.Path
    second_destination: pth.Path
    first_backup: pth.Path
    second_backup: pth.Path


@dc.dataclass(frozen=True, slots=True)
class _SettledDisposalCase:
    """Keep the backup files, descriptors, and injected failures together."""

    first_destination: pth.Path
    second_destination: pth.Path
    first_backup: pth.Path
    second_backup: pth.Path
    permission_error: PermissionError
    attempts: list[pth.Path]
    real_open: cabc.Callable[..., AbstractContextManager[int | None]]
    record: _PublishRecord
    state: _RollbackState
    context: _RecoveryContext


def _create_backup_paths(tmp_path: pth.Path) -> _BackupPaths:
    """Create the output and staging directories with two backup files."""
    output_root = tmp_path / "output"
    staging_dir = tmp_path / "staging"
    output_root.mkdir()
    staging_dir.mkdir()
    first_destination = output_root / "a.json"
    second_destination = output_root / "b.json"
    first_backup = output_root / "a.json.backup"
    second_backup = output_root / "b.json.backup"
    first_backup.write_bytes(b"first backup")
    second_backup.write_bytes(b"second backup")
    return _BackupPaths(
        output_root,
        staging_dir,
        first_destination,
        second_destination,
        first_backup,
        second_backup,
    )


@contextmanager
def _settled_disposal_case(
    tmp_path: pth.Path,
) -> cabc.Generator[_SettledDisposalCase, None, None]:
    """Create two real backups and keep their recovery descriptors pinned."""
    paths = _create_backup_paths(tmp_path)
    permission_error = PermissionError("first backup parent denied")
    permission_error.add_note("injected parent lookup note")
    attempts: list[pth.Path] = []

    with (
        parent_descriptor(paths.output_root) as output_fd,
        parent_descriptor(paths.staging_dir) as staging_fd,
    ):
        parent_identity = identity(output_fd)
        record = _PublishRecord(
            backups={
                paths.first_destination: paths.first_backup,
                paths.second_destination: paths.second_backup,
            },
            backup_signatures={
                paths.first_destination: _signature_of(paths.first_backup.lstat()),
                paths.second_destination: _signature_of(paths.second_backup.lstat()),
            },
            backup_parents={
                paths.first_destination: parent_identity,
                paths.second_destination: parent_identity,
            },
        )
        context = _RecoveryContext(
            staging_dir=paths.staging_dir,
            staging_fd=staging_fd,
            output_root=paths.output_root,
            output_root_fd=output_fd,
            output_root_identity=parent_identity,
            cause=OSError("publication failed"),
            token_factory=lambda _length: "settled-disposal-token",
        )
        yield _SettledDisposalCase(
            first_destination=paths.first_destination,
            second_destination=paths.second_destination,
            first_backup=paths.first_backup,
            second_backup=paths.second_backup,
            permission_error=permission_error,
            attempts=attempts,
            real_open=cleanup.open_existing_parent,
            record=record,
            state=_RollbackState(),
            context=context,
        )


def _interrupting_parent_open(
    case: _SettledDisposalCase,
) -> cabc.Callable[..., AbstractContextManager[int | None]]:
    """Refuse the first backup parent and interrupt the second lookup."""

    @contextmanager
    def interrupting_parent(
        root_fd: int,
        parts: cabc.Sequence[str],
        *,
        destination: pth.Path,
    ) -> cabc.Generator[int | None, None, None]:
        """Record each lookup and apply its configured failure."""
        case.attempts.append(destination)
        if destination == case.first_backup:
            raise case.permission_error
        if destination == case.second_backup:
            raise KeyboardInterrupt
        with case.real_open(root_fd, parts, destination=destination) as parent_fd:
            yield parent_fd

    return interrupting_parent


def _failure_with_details(
    failures: tuple[str, ...],
    details: tuple[str, ...],
) -> str | None:
    """Return a report entry containing every requested detail."""
    for failure in failures:
        if all(detail in failure for detail in details):
            return failure
    return None


def _first_permission_error(state: _RollbackState) -> PermissionError | None:
    """Return the original permission failure from rollback state."""
    for failure in state.failures:
        if isinstance(failure, PermissionError):
            return failure
    return None


def _disposal_warnings(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    """Return warnings emitted by the disposal command module."""
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == disposal.__name__
    ]


def _assert_interrupted_disposal_report(
    case: _SettledDisposalCase,
    error: RollbackIncompleteError,
) -> None:
    """Check that both the earlier refusal and later interruption are reported."""
    assert case.attempts == [case.first_backup, case.second_backup], (
        "the second backup must be attempted after the first refusal is recorded"
    )
    assert (
        _failure_with_details(
            error.failures,
            (
                "first backup parent denied",
                "injected parent lookup note",
                str(case.first_backup),
                str(case.first_destination),
            ),
        )
        is not None
    ), "the earlier error, its note, and destination context must survive"
    first_error = _first_permission_error(case.state)
    assert isinstance(first_error, PermissionError), (
        "the original permission exception must remain in rollback state"
    )
    assert first_error is case.permission_error, (
        "rollback must retain the exact original permission exception"
    )
    assert str(first_error) == "first backup parent denied", (
        "the original permission error must be preserved"
    )
    assert "injected parent lookup note" in getattr(first_error, "__notes__", ()), (
        "the original permission error note must be preserved"
    )
    assert _failure_with_details(error.failures, ("KeyboardInterrupt",)) is not None, (
        "the interruption that stopped the second disposal must be reported"
    )


def _assert_recovery_files(case: _SettledDisposalCase) -> None:
    """Check backup bytes and the manifest written by incomplete recovery."""
    assert case.first_backup.read_bytes() == b"first backup", (
        "the refused backup must remain available for recovery"
    )
    assert case.second_backup.read_bytes() == b"second backup", (
        "the interrupted backup must remain available for recovery"
    )
    manifest_path = case.context.staging_dir / "backup" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest == {
        str(case.first_backup): case.first_destination.name,
        str(case.second_backup): case.second_destination.name,
    }, "the recovery manifest must retain each backup-to-destination association"


@ANCHORED_ONLY
def test_settled_disposal_interrupt_retains_earlier_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later interrupt preserves an earlier refusal and writes its manifest."""
    with _settled_disposal_case(tmp_path) as case:
        monkeypatch.setattr(
            cleanup,
            "open_existing_parent",
            _interrupting_parent_open(case),
        )
        with (
            caplog.at_level(logging.WARNING, logger=disposal.__name__),
            pytest.raises(RollbackIncompleteError) as caught,
        ):
            durability.finalize_recovery(case.record, case.state, case.context)

    _assert_interrupted_disposal_report(case, caught.value)
    _assert_recovery_files(case)
    assert len(_disposal_warnings(caplog)) == 1, (
        "the disposal orchestration boundary must log the earlier refusal once"
    )
