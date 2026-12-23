"""Publication of validated benchmark artefact members.

Members are staged under a pinned output descriptor and moved only after
validation. Required ``dir_fd``-relative operations and ``O_NOFOLLOW`` support
are checked before output creation.

Every destination is preflighted before replacement and rechecked immediately
before rename. Directory components are opened through verified parent
descriptors, and the output path is rewalked from the filesystem root without
following links, so a detected ancestor swap aborts publication. Each recheck
and its operation are separate system calls, so a component moved after the
final recheck but before rename can still receive the member.

This module owns one rename at a time and the containment that makes it safe.
The publication transaction — backups, rollback, and recovery manifests —
lives in :mod:`benchmarks._archive_commit` and :mod:`benchmarks._archive_rollback`.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_fs import identity, rename_entry
from benchmarks._archive_leaf import leaf_mode, require_regular_leaf
from benchmarks._archive_stage_apply import _require_staged_identity
from benchmarks._archive_state import _file_signature_at, _FileSignature
from benchmarks._archive_verify import (
    verify_opened_chain,
    verify_parent_within_root,
    verify_path_chain,
)
from benchmarks._archive_walk import (
    ChainRecheck,
    _ChainRequest,
    open_directory_chain,
    open_existing_parent,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


@dc.dataclass(frozen=True, slots=True)
class StagedOutput:
    """A staged payload and the destination it will replace.

    Attributes
    ----------
    destination : pathlib.Path
        Absolute path the payload will be renamed onto.
    payload_parts : tuple[str, ...]
        Components of the payload path below the pinned payload directory.
    staged_identity : tuple[int, int]
        Device and inode observed through the writing descriptor after the
        payload was flushed.
    """

    destination: pth.Path
    payload_parts: tuple[str, ...]
    staged_identity: tuple[int, int]


#: Callback invoked with each payload basename after its rename succeeds.
type PayloadRetired = cabc.Callable[[str], None]

#: Callback invoked with each directory publication created, by root-relative
#: components, its device/inode identity (``None`` immediately after creation
#: before the identity is known), and its parent's identity, so the caller can
#: remove and sync exactly what it made.
type DirectoryCreated = cabc.Callable[
    [tuple[str, ...], tuple[int, int] | None, tuple[int, int]],
    None,
]

#: Callback invoked with the destination about to be installed, its verified
#: parent directory, and that directory's identity before the rename, so the
#: caller can attribute the rename and sync exactly that directory.
type BeforeInstall = cabc.Callable[
    [pth.Path, pth.Path, tuple[int, int]],
    None,
]


@dc.dataclass(frozen=True, slots=True)
class PublicationTarget:
    """The pinned descriptors publication operates through.

    Attributes
    ----------
    output_root : pathlib.Path
        Resolved extraction root that bounds every destination.
    output_fd : int
        Pinned descriptor for *output_root*, held by the output-directory lock.
    payload_fd : int
        Pinned descriptor for the private staging payload directory.
    """

    output_root: pth.Path
    output_fd: int
    payload_fd: int


def _preflight_targets(
    outputs: cabc.Sequence[StagedOutput],
    *,
    output_root: pth.Path,
    output_fd: int,
) -> None:
    """Reject every existing non-regular destination before publication."""
    for output in outputs:
        relative = output.destination.relative_to(output_root)
        try:
            with open_existing_parent(
                output_fd,
                relative.parts[:-1],
                destination=output.destination,
            ) as parent_fd:
                if parent_fd is None:
                    continue
                require_regular_leaf(
                    leaf_mode(parent_fd, relative.parts[-1]),
                    destination=output.destination,
                )
        except OSError as exc:
            # The descriptor-relative stat reports only the basename, so attach
            # the full destination: two `baseline.json` members in different
            # directories are otherwise indistinguishable.
            exc.add_note(f"while preflighting {output.destination}")
            raise


@dc.dataclass(frozen=True, slots=True)
class _ParentRequest:
    """The destination, recheck, and creation callback for one parent walk.

    Attributes
    ----------
    destination : pathlib.Path
        Destination whose parent is being created, used in diagnostics.
    recheck : ChainRecheck
        Revalidates the pinned root and the components opened so far.
    on_created : DirectoryCreated or None
        Called with the opened components, directory identity, and parent
        identity for each directory created here.
    """

    destination: pth.Path
    recheck: ChainRecheck
    on_created: DirectoryCreated | None


@contextmanager
def _created_verified_parent(
    output_fd: int,
    parts: cabc.Sequence[str],
    *,
    request: _ParentRequest,
) -> cabc.Generator[int, None, None]:
    """Create the member parent and confirm its path still identifies it."""
    destination = request.destination
    create = _ChainRequest(
        destination,
        create=True,
        recheck=request.recheck,
        on_created=request.on_created,
    )
    with open_directory_chain(output_fd, parts, request=create) as parent_fd:
        with open_directory_chain(
            output_fd,
            parts,
            request=_ChainRequest(destination, create=False),
        ) as reopened:
            if identity(reopened) != identity(parent_fd):
                msg = f"destination directory changed during publication: {destination}"
                raise ValueError(msg)
        yield parent_fd


@dc.dataclass(frozen=True, slots=True)
class _InstallRequest:
    """The one rename that makes a staged member visible at its destination.

    Attributes
    ----------
    destination : pathlib.Path
        Absolute destination the payload is renamed onto.
    payload_name : str
        Single component of the staged payload below the payload directory.
    """

    destination: pth.Path
    payload_name: str


@dc.dataclass(frozen=True, slots=True)
class Publisher:
    """Replace staged payloads through one pinned pair of descriptors.

    Preflight every destination first, then replace them one at a time. The
    caller owns the transaction around this sequence; each replacement is
    atomic on its own, and each is revalidated immediately before its rename.

    Attributes
    ----------
    target : PublicationTarget
        The pinned output root and private payload directory.
    expected_root : tuple[int, int]
        Device and inode identity the output root must keep reporting.
    on_retired : PayloadRetired
        Called with each payload basename after its rename succeeds.
    on_created : DirectoryCreated or None
        Called with the root-relative components and identity of each
        directory this publication created, so a failed run can remove what
        it made.
    before_install : BeforeInstall or None
        Called with each destination, its verified parent directory, and that
        directory's identity before the rename, so commit can attribute the
        rename and sync the directory that received it.
    expected : collections.abc.Mapping[pathlib.Path, _FileSignature or None]
        Signature each destination is expected to have during preparation.
        Every output's own destination is rechecked through the verified
        parent descriptor immediately before its rename.
    """

    target: PublicationTarget
    expected_root: tuple[int, int]
    on_retired: PayloadRetired
    on_created: DirectoryCreated | None = None
    before_install: BeforeInstall | None = None
    expected: cabc.Mapping[pth.Path, _FileSignature | None] = dc.field(
        default_factory=dict
    )

    @property
    def output_root(self) -> pth.Path:
        """The resolved output root every destination is checked against."""
        return self.target.output_root

    def preflight(self, outputs: cabc.Sequence[StagedOutput]) -> None:
        """Reject every existing non-regular destination before any rename.

        Parameters
        ----------
        outputs : collections.abc.Sequence[StagedOutput]
            Staged members whose destinations are checked before publication.

        Raises
        ------
        ValueError
            If the output root or a destination path changed, or an existing
            destination leaf is not a regular file.
        OSError
            If a directory or destination cannot be inspected.
        """  # ruff: ignore[docstring-extraneous-exception] - filesystem errors propagate.
        verify_path_chain(self.output_root, self.expected_root)
        _preflight_targets(
            outputs,
            output_root=self.output_root,
            output_fd=self.target.output_fd,
        )

    def replace(self, output: StagedOutput) -> None:
        """Replace one destination through verified directory descriptors.

        Parameters
        ----------
        output : StagedOutput
            Staged payload and destination to publish.

        Raises
        ------
        ValueError
            If the root or destination path changed, the destination leaf is
            not a regular file, or the destination no longer matches the
            signature recorded during preparation.
        OSError
            If the destination parent cannot be opened or the rename fails.
        """  # ruff: ignore[docstring-extraneous-exception] - delegated errors propagate.
        verify_path_chain(self.output_root, self.expected_root)
        relative = output.destination.relative_to(self.output_root)
        try:
            self._replace(output, relative)
        except OSError as exc:
            exc.add_note(f"while publishing {output.destination}")
            raise

    def _recheck_root(
        self,
        prefix: cabc.Sequence[str],
        identities: cabc.Sequence[tuple[int, int]],
    ) -> None:
        """Revalidate the pinned root and every already-opened parent."""
        verify_path_chain(self.output_root, self.expected_root)
        if prefix:
            verify_opened_chain(
                self.output_root,
                names=tuple(prefix),
                expected=tuple(identities),
                expected_root=self.expected_root,
            )

    def _replace(self, output: StagedOutput, relative: pth.Path) -> None:
        """Verify the parent, record install intent, then rename the payload."""
        parent = self.output_root.joinpath(*relative.parts[:-1])
        with _created_verified_parent(
            self.target.output_fd,
            relative.parts[:-1],
            request=_ParentRequest(
                output.destination,
                self._recheck_root,
                self.on_created,
            ),
        ) as parent_fd:
            # Rewalk the parent path without following a link, checking the
            # locked root and the parent in the same walk. A separate root
            # check would accept a parent moved beneath a replacement root
            # between the two traversals.
            verify_parent_within_root(
                parent,
                identity(parent_fd),
                root=self.output_root,
                expected_root=self.expected_root,
            )
            require_regular_leaf(
                leaf_mode(parent_fd, relative.parts[-1]),
                destination=output.destination,
            )
            with open_directory_chain(
                self.target.payload_fd,
                output.payload_parts[:-1],
                request=_ChainRequest(output.destination, create=False),
            ) as source_fd:
                _require_staged_identity(output, source_fd)
                self._require_unchanged_destination(
                    output,
                    parent_fd=parent_fd,
                    leaf=relative.parts[-1],
                )
                if self.before_install is not None:
                    self.before_install(output.destination, parent, identity(parent_fd))
                self.install(
                    _InstallRequest(output.destination, output.payload_parts[-1]),
                    source_fd=source_fd,
                    destination_fd=parent_fd,
                )
                # The staged entry no longer exists under its old name, so drop
                # it from cleanup ownership. Without this, a file another writer
                # later placed at that basename would be unlinked as "owned".
                self.on_retired(output.payload_parts[-1])

    def _require_unchanged_destination(
        self,
        output: StagedOutput,
        *,
        parent_fd: int,
        leaf: str,
    ) -> None:
        """Recheck the destination through its verified parent before rename."""
        expected = self.expected.get(output.destination)
        if _file_signature_at(parent_fd, leaf) != expected:
            msg = f"destination changed after preparation: {output.destination}"
            raise ValueError(msg)

    @staticmethod
    def install(
        request: _InstallRequest,
        *,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Rename the staged payload onto its destination.

        This is the single step that makes a member visible at its
        destination, so it is also the seam a transaction test drives: a
        subclass can fail or delay it, or install a different file first, and
        the transaction's behaviour is the behaviour a real rename produces.

        Parameters
        ----------
        request : _InstallRequest
            The destination and the staged payload's basename.
        source_fd : int
            Borrowed descriptor for the private payload directory.
        destination_fd : int
            Borrowed descriptor for the verified destination parent.

        Raises
        ------
        OSError
            If the rename itself fails.
        """  # ruff: ignore[docstring-extraneous-exception] - delegated rename raises.
        rename_entry(
            request.payload_name,
            request.destination.name,
            source_fd=source_fd,
            destination_fd=destination_fd,
        )
