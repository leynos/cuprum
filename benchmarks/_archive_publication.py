"""Publication of validated benchmark artefact members.

Members are staged under a pinned output-directory descriptor and moved into
place only after every member has been validated. Publication requires
``dir_fd``-relative operations and ``O_NOFOLLOW``; a platform without them is
rejected before an output directory is created.

All existing destinations are preflighted before the first replacement, and
each destination is checked again immediately before its rename. Every
directory component is opened relative to a verified parent descriptor, and
the resolved output path is rewalked from the filesystem root without
following links, so a swapped ancestor observed by a recheck aborts publication
instead of redirecting it. Each recheck and the operation it guards are separate
system calls, so a component moved after the final recheck and before the
rename can still receive the member; that interval is outside the guarantee.
Content validation finishes before publication starts; a publication failure can
still leave earlier files replaced, and whole-set rollback remains tracked in
issue #785.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_fs import (
    identity,
    leaf_mode,
    rename_entry,
    require_operations,
    require_regular_leaf,
)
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
    """

    destination: pth.Path
    payload_parts: tuple[str, ...]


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


@contextmanager
def _created_verified_parent(
    output_fd: int,
    parts: cabc.Sequence[str],
    *,
    destination: pth.Path,
    recheck: ChainRecheck,
) -> cabc.Iterator[int]:
    """Create the member parent and confirm its path still identifies it."""
    with open_directory_chain(
        output_fd,
        parts,
        request=_ChainRequest(destination, create=True, recheck=recheck),
    ) as parent_fd:
        with open_directory_chain(
            output_fd,
            parts,
            request=_ChainRequest(destination, create=False),
        ) as reopened:
            if identity(reopened) != identity(parent_fd):
                msg = f"destination directory changed during publication: {destination}"
                raise ValueError(msg)
        yield parent_fd


#: Callback invoked with each payload basename after its rename succeeds.
type PayloadRetired = cabc.Callable[[str], None]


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


@dc.dataclass(frozen=True, slots=True)
class _Publisher:
    """Replace staged payloads through one pinned pair of descriptors."""

    output_root: pth.Path
    output_fd: int
    payload_fd: int
    expected_root: tuple[int, int]
    on_retired: PayloadRetired

    def publish(self, outputs: cabc.Sequence[StagedOutput]) -> None:
        """Preflight every target, then replace each destination."""
        verify_path_chain(self.output_root, self.expected_root)
        _preflight_targets(
            outputs,
            output_root=self.output_root,
            output_fd=self.output_fd,
        )
        for output in outputs:
            self._publish_one(output)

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

    def _publish_one(self, output: StagedOutput) -> None:
        """Replace one destination through verified directory descriptors."""
        relative = output.destination.relative_to(self.output_root)
        try:
            self._replace(output, relative)
        except OSError as exc:
            exc.add_note(f"while publishing {output.destination}")
            raise

    def _replace(self, output: StagedOutput, relative: pth.Path) -> None:
        """Create the member parent, revalidate it, then rename the payload."""
        parent = self.output_root.joinpath(*relative.parts[:-1])
        verify_path_chain(self.output_root, self.expected_root)
        with _created_verified_parent(
            self.output_fd,
            relative.parts[:-1],
            destination=output.destination,
            recheck=self._recheck_root,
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
                self.payload_fd,
                output.payload_parts[:-1],
                request=_ChainRequest(output.destination, create=False),
            ) as source_fd:
                rename_entry(
                    output.payload_parts[-1],
                    relative.parts[-1],
                    source_fd=source_fd,
                    destination_fd=parent_fd,
                )
                # The staged entry no longer exists under its old name, so drop
                # it from cleanup ownership. Without this, a file another writer
                # later placed at that basename would be unlinked as "owned".
                self.on_retired(output.payload_parts[-1])


def publish_staged_outputs(
    outputs: cabc.Sequence[StagedOutput],
    *,
    target: PublicationTarget,
    on_retired: PayloadRetired | None = None,
) -> None:
    """Move validated staged members to their destinations.

    Every existing destination is checked without following links before any
    replacement; the check is repeated immediately before each rename. A
    destination that is a symlink, FIFO, socket, device, or directory is
    rejected. Content validation has already completed, but a publication
    failure can leave earlier files replaced; transactional rollback is
    tracked in issue #785.

    Parameters
    ----------
    outputs : collections.abc.Sequence[StagedOutput]
        Staged payloads and their destinations in archive order.
    target : PublicationTarget
        The pinned output root and private payload directory.
    on_retired : collections.abc.Callable[[str], None]
        Called with each payload basename after its rename succeeds, so the
        caller can retire it from cleanup ownership.

    Raises
    ------
    RuntimeError
        If anchored directory operations are unavailable.
    ValueError
        If a destination escapes *output_root*, the output path changes, or a
        destination is not a regular file.
    OSError
        If a directory or the final replacement cannot be created. The
        affected destination is attached as a note.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these errors.
    require_operations()
    _Publisher(
        output_root=target.output_root,
        output_fd=target.output_fd,
        payload_fd=target.payload_fd,
        expected_root=identity(target.output_fd),
        on_retired=on_retired if on_retired is not None else _ignore,
    ).publish(outputs)


def _ignore(_name: str) -> None:
    """Discard a retirement notification from a caller that does not track it."""
