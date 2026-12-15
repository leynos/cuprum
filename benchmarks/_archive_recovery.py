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
        failures: cabc.Iterable[OSError] = (),
        manifest_written: bool = False,
    ) -> None:
        """Record the staging directory, unresolved outputs, and failures.

        Parameters
        ----------
        staging_dir : pathlib.Path
            Staging directory retaining the recovery files.
        unresolved : collections.abc.Iterable[pathlib.Path]
            Outputs whose removal or ownership could not be settled.
        failures : collections.abc.Iterable[OSError]
            The rollback and bookkeeping operations that failed.
        manifest_written : bool
            Whether this recovery attempt rewrote the backup manifest. When it
            is ``False``, any manifest on disk is the preparation-time one and
            must not be presented as an accurate record.
        """
        self.staging_dir = staging_dir
        self.unresolved = tuple(unresolved)
        self.failures = tuple(f"{type(exc).__name__}: {exc}" for exc in failures)
        manifest = staging_dir / "backup" / "manifest.json"
        pending = ", ".join(sorted(str(path) for path in self.unresolved))
        detail = f"; unresolved: {pending}" if pending else ""
        # The failure list proves recovery is genuinely incomplete even when
        # no destination could be named, such as a failed directory sync.
        trouble = "; ".join(self.failures)
        trouble_detail = f"; failures: {trouble}" if trouble else ""
        exists = False
        with suppress(OSError):
            exists = manifest.exists()
        if manifest_written:
            recovery = f"see the refreshed {manifest}"
        elif exists:
            recovery = (
                f"{manifest} is stale: written during preparation and not "
                "refreshed by this recovery"
            )
        else:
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
    # An interruption here must still surface as incomplete recovery.
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        record("prepared temporary cleanup", exc)
    manifest_written = False
    try:
        present, uninspectable = existing_backups(progress.backups)
        # `unknown` is the set the unresolved manifest publishes, so a
        # destination whose backup could not be inspected must land there,
        # not only in the error text.
        state.unknown.update(uninspectable)
        unresolved |= set(uninspectable)
        update_backup_manifest(
            present,
            staging_dir=context.staging_dir,
            output_root=context.output_root,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - staging must be retained
        record("backup manifest", exc)
    else:
        manifest_written = True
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
    raise RollbackIncompleteError(
        context.staging_dir,
        unresolved=unresolved,
        failures=state.failures,
        manifest_written=manifest_written,
    ) from context.cause
