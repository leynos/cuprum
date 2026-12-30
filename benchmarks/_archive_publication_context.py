"""Publication transaction context and recovery-context construction.

The commit phase receives one :class:`Publication` value carrying its pinned
descriptors, progress record, staging tree, and callbacks. When a commit fails,
these helpers build the recovery context handed to rollback.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from benchmarks._archive_limits import ArchiveLimits
from benchmarks._archive_snapshot import _SnapshotBudget
from benchmarks._archive_state import _RecoveryContext

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_naming import TokenFactory
    from benchmarks._archive_publication import PublicationTarget
    from benchmarks._archive_state import _PublishRecord


@dc.dataclass(frozen=True, slots=True)
class Publication:
    """The context one publication transaction runs in.

    Attributes
    ----------
    target : PublicationTarget
        The pinned output root and private payload directory.
    record : _PublishRecord
        Publication record carrying the staged payload signatures, and
        receiving the backups, ownership signatures, and created directories.
    staging_dir : pathlib.Path
        Retained staging directory named in recovery reports.
    staging_fd : int
        Borrowed descriptor for the pinned staging directory; manifest
        operations run relative to it.
    token_factory : collections.abc.Callable[[int], str]
        Shared source for generated staging, payload, backup, restore, and
        manifest names.
    on_retired : collections.abc.Callable[[str], None] or None
        Called with each payload basename after its rename succeeds.
    on_manifest_created : collections.abc.Callable[[tuple[int, int]], None] or None
        Called with the recovery-manifest directory's identity once it is
        created, so staging cleanup can verify ownership before removal.
    limits : ArchiveLimits
        Extraction ceilings that also bound the logical bytes copied into
        independent destination snapshots.
    """

    target: PublicationTarget
    record: _PublishRecord
    staging_dir: pth.Path
    staging_fd: int
    token_factory: TokenFactory
    on_retired: cabc.Callable[[str], None] | None = None
    on_manifest_created: cabc.Callable[[tuple[int, int]], None] | None = None
    limits: ArchiveLimits = dc.field(default_factory=ArchiveLimits)

    snapshot_budget: _SnapshotBudget = dc.field(init=False)

    def __post_init__(self) -> None:
        """Create the per-transaction snapshot budget from *limits*."""
        object.__setattr__(
            self,
            "snapshot_budget",
            _SnapshotBudget(limits=self.limits),
        )


def _recovery_context(
    publication: Publication,
    root_identity: tuple[int, int],
    cause: BaseException,
) -> _RecoveryContext:
    """Build the recovery context for a failed publication transaction."""
    target = publication.target
    return _RecoveryContext(
        staging_dir=publication.staging_dir,
        staging_fd=publication.staging_fd,
        output_root=target.output_root,
        output_root_fd=target.output_fd,
        output_root_identity=root_identity,
        cause=cause,
        token_factory=publication.token_factory,
    )
