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
    ) -> None:
        """Record the staging directory, unresolved outputs, and failures."""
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
        manifest_written = False
        with suppress(OSError):
            manifest_written = manifest.exists()
        recovery = (
            f"see {manifest}"
            if manifest_written
            else "no recovery manifest could be written"
        )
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
    with suppress(BaseException):
        remove_prepared_temps(progress.prepared)
    with suppress(BaseException):
        update_backup_manifest(
            existing_backups(progress.backups),
            staging_dir=context.staging_dir,
            output_root=context.output_root,
        )
    if unresolved:
        with suppress(BaseException):
            write_unresolved_manifest(
                context.staging_dir,
                removals=state.removals,
                unknown=state.unknown,
                pending=pending,
            )
    raise RollbackIncompleteError(
        context.staging_dir,
        unresolved=unresolved,
        failures=state.failures,
    ) from context.cause
