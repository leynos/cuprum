"""Recovery reporting for benchmark artefact publication.

When rollback cannot finish, the publication transaction retains its staging
directory and reports what it could not settle. This module owns that report:
the incomplete-rollback error and the best-effort manifest writes that keep an
operator able to recover by hand.
"""

from __future__ import annotations

import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import remove_prepared_temps
from benchmarks._archive_manifests import (
    existing_backups,
    update_backup_manifest,
    write_unresolved_manifest,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import (
        _PublishProgress,
        _RecoveryContext,
        _RollbackState,
    )


def _as_oserror(operation: str, exc: BaseException) -> OSError:
    """Describe a bookkeeping failure as a stable OSError entry."""
    error = OSError(f"{operation} failed ({type(exc).__name__}: {exc})")
    error.__cause__ = exc
    return error


type _ManifestState = typ.Literal["refreshed", "stale", "missing"]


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
            Whether this recovery attempt refreshed the backup manifest. A
            stale manifest is the preparation-time one and must not be
            presented as an accurate record. The caller probes the filesystem
            inside its own interruption guard; the constructor performs no
            filesystem access, so it cannot raise while reporting a failed
            rollback.
        """
        self.staging_dir = staging_dir
        self.unresolved = tuple(unresolved)
        self.failures = tuple(f"{type(exc).__name__}: {exc}" for exc in failures)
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
                    f"{manifest_path} is stale: written during preparation and "
                    "not refreshed by this recovery"
                )
            case _:
                recovery = "no recovery manifest could be written"
        super().__init__(
            f"rollback incomplete; recovery files retained in "
            f"{staging_dir} ({recovery}){detail}{trouble_detail}"
        )


def raise_incomplete(
    progress: _PublishProgress,
    state: _RollbackState,
    context: _RecoveryContext,
) -> typ.NoReturn:
    """Retain staging and raise the incomplete-rollback error.

    Parameters
    ----------
    progress : _PublishProgress
        Publication progress carrying the prepared temporaries and backups.
    state : _RollbackState
        The rollback outcomes collected before recovery was abandoned.
    context : _RecoveryContext
        The staging directory, output root, and originating failure.

    Raises
    ------
    RollbackIncompleteError
        Always, chained to the originating publication failure.
    """
    pending = set(progress.published) - state.resolved
    unresolved = state.removals | state.unknown | state.failed | pending

    def record(operation: str, exc: BaseException) -> None:
        """Record a failed bookkeeping step without abandoning recovery."""
        state.failures.append(_as_oserror(operation, exc))

    # Every bookkeeping step below must still raise the incomplete-rollback
    # error so staging is retained, but a failure must not silently disappear
    # from the report: an unwritten manifest leaves the preparation-time one
    # on disk, still listing backups that rollback has already discarded.
    try:
        remove_prepared_temps(progress.prepared)
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        record("prepared temporary cleanup", exc)
    refreshed, uninspectable = _refresh_backup_manifest(progress, context, record)
    manifest_written = refreshed
    # `unknown` is the set the unresolved manifest publishes, so a destination
    # whose backup could not be inspected must land there, not only in the
    # error text.
    state.unknown.update(uninspectable)
    unresolved |= set(uninspectable)
    if unresolved:
        try:
            write_unresolved_manifest(
                context.staging_dir,
                removals=state.removals,
                unknown=state.unknown,
                pending=pending,
            )
        except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
            record("unresolved manifest", exc)
    manifest_state = _manifest_state(
        context.staging_dir,
        manifest_written=manifest_written,
    )
    raise RollbackIncompleteError(
        context.staging_dir,
        unresolved=unresolved,
        failures=state.failures,
        manifest=manifest_state,
    ) from context.cause


def _refresh_backup_manifest(
    progress: _PublishProgress,
    context: _RecoveryContext,
    record: cabc.Callable[[str, BaseException], None],
) -> tuple[bool, tuple[pth.Path, ...]]:
    """Rewrite the backup manifest, returning its status and uninspectable set."""
    manifest_dir = context.staging_dir / "backup"
    with suppress(BaseException):
        # Preparation only creates this directory when it writes the manifest,
        # so a failure before that leaves it absent; both manifests write here.
        manifest_dir.mkdir(parents=True, exist_ok=True)
    try:
        present, uninspectable = existing_backups(progress.backups)
        update_backup_manifest(
            present,
            staging_dir=context.staging_dir,
            output_root=context.output_root,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        record("backup manifest", exc)
        return False, ()
    return True, uninspectable


def _manifest_state(
    staging_dir: pth.Path,
    *,
    manifest_written: bool,
) -> _ManifestState:
    """Classify the backup manifest this recovery attempt leaves behind."""
    if manifest_written:
        return "refreshed"
    with suppress(BaseException):
        if (staging_dir / "backup" / "manifest.json").exists():
            return "stale"
    return "missing"
