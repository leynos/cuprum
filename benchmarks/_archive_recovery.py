"""Recovery reporting for benchmark artefact publication.

When rollback cannot finish, the publication transaction retains its staging
directory and reports what it could not settle. This module owns that report:
the incomplete-rollback error and the best-effort manifest writes that keep an
operator able to recover by hand.
"""

from __future__ import annotations

import errno
import typing as typ

from benchmarks._archive_backup_inspection import existing_backups
from benchmarks._archive_fs import close_descriptor, identity
from benchmarks._archive_manifest_directory import (
    MANIFEST_DIRECTORY_NAME,
    backup_manifest_exists,
    create_manifest_directory,
    open_manifest_directory,
)
from benchmarks._archive_manifests import (
    ManifestTarget,
    UnresolvedDestinations,
    write_backup_manifest,
    write_unresolved_manifest,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import (
        _PublishRecord,
        _RecoveryContext,
        _RollbackState,
    )


def _as_oserror(operation: str, exc: BaseException) -> OSError:
    """Describe a bookkeeping failure as a stable OSError entry."""
    detail = f"{type(exc).__name__}: {exc}"
    notes = getattr(exc, "__notes__", ())
    if notes:
        detail = f"{detail}; {'; '.join(notes)}"
    error = OSError(f"{operation} failed ({detail})")
    error.__cause__ = exc
    return error


type _ManifestState = typ.Literal["refreshed", "stale", "missing"]
type _NoteFailure = cabc.Callable[[str, BaseException], None]


class RollbackIncompleteError(RuntimeError):
    """Publication rollback could not restore every destination.

    Attributes
    ----------
    staging_dir : pathlib.Path
        Staging directory retaining the recovery manifests.
    unresolved : tuple[pathlib.Path, ...]
        Outputs whose removal or ownership could not be settled.
    failures : tuple[str, ...]
        Stable descriptions of the rollback operations that failed.
    """

    def __init__(
        self,
        staging_dir: pth.Path,
        *,
        unresolved: cabc.Iterable[pth.Path] = (),
        failures: cabc.Iterable[BaseException] = (),
        manifest: _ManifestState = "missing",
    ) -> None:
        """Record the staging directory, unresolved outputs, and failures.

        Parameters
        ----------
        staging_dir : pathlib.Path
            Staging directory retaining the recovery files.
        unresolved : collections.abc.Iterable[pathlib.Path]
            Outputs whose removal or ownership could not be settled.
        failures : collections.abc.Iterable[BaseException]
            The rollback and bookkeeping operations that failed, including an
            interruption that stopped recovery.
        manifest : _ManifestState
            Whether this recovery attempt refreshed the backup manifest.
            ``"stale"`` means a manifest exists but this recovery could not
            confirm refreshing it, so the existing file must be checked
            against the retained backups. The caller probes the filesystem
            inside its own guard; the constructor performs no filesystem
            access, so it cannot raise while reporting a failed rollback.
        """
        self.staging_dir = staging_dir
        self.unresolved = tuple(unresolved)
        self.failures = tuple(_failure_detail(exc) for exc in failures)
        pending = ", ".join(sorted(str(path) for path in self.unresolved))
        detail = f"; unresolved: {pending}" if pending else ""
        # The failure list proves recovery is genuinely incomplete even when
        # no destination could be named, such as a failed directory sync.
        trouble = "; ".join(self.failures)
        trouble_detail = f"; failures: {trouble}" if trouble else ""
        manifest_path = staging_dir / "backup" / "manifest.json"
        match manifest:
            case "refreshed":
                recovery = f"see the refreshed {manifest_path}"
            case "stale":
                recovery = (
                    f"{manifest_path} is stale: refresh could not be confirmed; "
                    "the existing manifest must be checked"
                )
            case _:
                recovery = f"the backup manifest could not be written: {manifest_path}"
        super().__init__(
            f"rollback incomplete; recovery files retained in "
            f"{staging_dir} ({recovery}){detail}{trouble_detail}"
        )


def _failure_detail(exc: BaseException) -> str:
    """Format a rollback failure with any diagnostic notes it carries."""
    detail = f"{type(exc).__name__}: {exc}"
    notes = getattr(exc, "__notes__", ())
    if notes:
        detail = f"{detail}; {'; '.join(notes)}"
    if isinstance(exc, BaseExceptionGroup):
        children = "; ".join(_failure_detail(child) for child in exc.exceptions)
        detail = f"{detail}; [{children}]"
    return detail


def _require_manifest_identity(
    record: _PublishRecord,
    manifest_fd: int,
) -> None:
    """Reject an existing manifest directory whose identity is unrecorded or changed."""
    expected = record.manifest_identity
    if expected is None:
        msg = (
            "manifest directory ownership was never recorded: "
            f"{MANIFEST_DIRECTORY_NAME}"
        )
        raise OSError(errno.ESTALE, msg, MANIFEST_DIRECTORY_NAME)
    if identity(manifest_fd) != expected:
        msg = (
            "manifest directory changed before recovery write: "
            f"{MANIFEST_DIRECTORY_NAME}"
        )
        raise OSError(errno.ESTALE, msg, MANIFEST_DIRECTORY_NAME)


def _open_recorded_manifest_directory(
    record: _PublishRecord,
    context: _RecoveryContext,
    note_failure: _NoteFailure,
) -> int | None:
    """Open the existing manifest directory and verify its recorded identity."""
    try:
        manifest_fd = open_manifest_directory(context.staging_fd)
    except BaseException as exc:  # ruff: ignore[blind-except] - best-effort reporting
        note_failure("manifest directory", exc)
        return None
    try:
        _require_manifest_identity(record, manifest_fd)
    except BaseException as exc:  # ruff: ignore[blind-except] - best-effort reporting
        _close_manifest_directory(manifest_fd, note_failure)
        note_failure("manifest directory", exc)
        return None
    return manifest_fd


def _manifest_directory_for_recovery(
    record: _PublishRecord,
    context: _RecoveryContext,
    note_failure: _NoteFailure,
) -> int | None:
    """Open or create the recovery-manifest directory through the staging fd."""

    def record_created(observed: tuple[int, int]) -> None:
        """Record the identity of the manifest directory this run created."""
        record.manifest_identity = observed

    try:
        return create_manifest_directory(
            context.staging_fd,
            on_created=record_created,
        )
    except FileExistsError:
        return _open_recorded_manifest_directory(record, context, note_failure)
    except BaseException as exc:  # ruff: ignore[blind-except] - best-effort reporting
        note_failure("manifest directory", exc)
        if record.manifest_identity is None:
            return None
    return _open_recorded_manifest_directory(record, context, note_failure)


def _manifest_target(context: _RecoveryContext) -> ManifestTarget:
    """Build the pinned root target for manifest durability."""
    return ManifestTarget(
        output_root=context.output_root,
        output_fd=context.output_root_fd,
        output_identity=context.output_root_identity,
        token_factory=context.token_factory,
    )


def _refresh_backup_manifest(
    record: _PublishRecord,
    context: _RecoveryContext,
    note_failure: _NoteFailure,
    manifest_fd: int | None,
) -> tuple[bool, tuple[pth.Path, ...]]:
    """Rewrite the backup manifest and return inspection failures by destination.

    Inspection is separate from writing so a failed write still preserves any
    destinations whose backups could not be inspected.

    Returns
    -------
    tuple[bool, tuple[pathlib.Path, ...]]
        Whether the manifest was rewritten, and the destinations whose
        backups could not be inspected.
    """
    present: dict[pth.Path, pth.Path] = {}
    uninspectable: list[pth.Path] = []
    try:
        for outcome in existing_backups(
            record.backups,
            signatures=record.backup_signatures,
            target=_manifest_target(context),
            parent_identities=record.backup_parents,
        ):
            match outcome.status:
                case "error":
                    failure = outcome.failure
                    if failure is None:
                        failure = RuntimeError(
                            "an inspection error outcome did not retain its exception"
                        )
                    note_failure(
                        f"backup inspection for {outcome.destination}",
                        failure,
                    )
                    uninspectable.append(outcome.destination)
                case "present":
                    present[outcome.destination] = outcome.backup
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        note_failure("backup inspection", exc)
        return False, tuple(record.backups)
    if manifest_fd is None:
        return False, tuple(uninspectable)
    try:
        write_backup_manifest(
            present,
            manifest_fd=manifest_fd,
            staging_fd=context.staging_fd,
            target=_manifest_target(context),
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        note_failure("backup manifest", exc)
        return False, tuple(uninspectable)
    return True, tuple(uninspectable)


def _manifest_state(
    context: _RecoveryContext,
    *,
    manifest_written: bool,
    note_failure: _NoteFailure,
) -> _ManifestState:
    """Classify the backup manifest this recovery attempt leaves behind."""
    if manifest_written:
        return "refreshed"
    try:
        present = backup_manifest_exists(context.staging_fd)
    except OSError as exc:
        note_failure("backup manifest probe", exc)
        # Without a confirmed probe result, the existing manifest must be
        # checked rather than treating it as absent or current.
        return "stale"
    return "stale" if present else "missing"


def _close_manifest_directory(
    manifest_fd: int,
    note_failure: _NoteFailure,
) -> None:
    """Close the recovery-manifest descriptor, recording a close failure."""
    try:
        close_descriptor(manifest_fd)
    except BaseException as exc:  # ruff: ignore[blind-except] - best-effort reporting
        note_failure("manifest directory", exc)


def _write_unresolved_manifest(
    manifest_fd: int,
    context: _RecoveryContext,
    outputs: UnresolvedDestinations,
    note_failure: _NoteFailure,
) -> None:
    """Write the unresolved manifest for the rollback outcomes."""
    try:
        write_unresolved_manifest(
            manifest_fd=manifest_fd,
            staging_fd=context.staging_fd,
            target=_manifest_target(context),
            outputs=outputs,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        note_failure("unresolved manifest", exc)


def persist_incomplete_recovery(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> RollbackIncompleteError:
    """Persist recovery manifests and return the incomplete-rollback error.

    Parameters
    ----------
    record : _PublishRecord
        Publication record carrying the backups and staging ownership.
    state : _RollbackState
        The rollback outcomes collected before recovery was abandoned.
    context : _RecoveryContext
        The staging tree, output root, and originating failure.

    Returns
    -------
    RollbackIncompleteError
        The recovery report, ready for the caller to raise from the original
        publication failure after best-effort manifest writes and probes.
    """
    pending = set(record.published) - state.resolved
    unresolved = state.removals | state.unknown | state.failed | pending

    def note_failure(operation: str, exc: BaseException) -> None:
        """Record a failed bookkeeping step without abandoning recovery."""
        state.failures.append(_as_oserror(operation, exc))

    # A bookkeeping failure must not silently disappear from the report: an
    # unwritten manifest leaves whatever was on disk, possibly listing backups
    # that rollback has already discarded.
    refreshed = False
    manifest_fd = _manifest_directory_for_recovery(
        record,
        context,
        note_failure,
    )
    try:
        refreshed, uninspectable = _refresh_backup_manifest(
            record,
            context,
            note_failure,
            manifest_fd,
        )
        # `unknown` is the set the unresolved manifest publishes, so a
        # destination whose backup could not be inspected must land there, not
        # only in the error text.
        state.unknown.update(uninspectable)
        unresolved |= set(uninspectable)
        if unresolved and manifest_fd is not None:
            _write_unresolved_manifest(
                manifest_fd,
                context,
                UnresolvedDestinations(
                    removals=tuple(state.removals),
                    unknown=tuple(state.unknown),
                    pending=tuple(pending),
                ),
                note_failure,
            )
    finally:
        if manifest_fd is not None:
            _close_manifest_directory(manifest_fd, note_failure)
    manifest_state = _manifest_state(
        context,
        manifest_written=refreshed,
        note_failure=note_failure,
    )
    return RollbackIncompleteError(
        context.staging_dir,
        unresolved=unresolved,
        failures=state.failures,
        manifest=manifest_state,
    )
