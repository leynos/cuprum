"""Bounded extraction of GitHub Actions artefact archives.

The HTTP layer caps the compressed download, so this module owns the matching
expanded-size policy: only STORED and DEFLATED members are accepted, a bounded
preflight counts central-directory records before ``ZipFile`` allocates them,
and per-member, whole-archive, and member-count ceilings bound the rest.

Central-directory parsing lives in :mod:`benchmarks._archive_preflight`, and
raw-name, layout, and lock-path policy in :mod:`benchmarks._archive_layout`.
An exclusive output-directory lock pins the output root across staging and
publication, and every staging and destination operation is relative to a
verified descriptor. Extraction therefore fails before creating any output
directory on a platform without anchored directory operations.
"""

from __future__ import annotations

import dataclasses as dc
import io
import secrets
import sys
import typing as typ
import zipfile
from contextlib import contextmanager

from benchmarks._archive_destination import require_directory_records_resolvable
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
    open_file_descriptor,
    open_payload_file,
    require_operations,
)
from benchmarks._archive_layout import (
    MemberPath,
    OutputTarget,
    plan_member_paths,
    require_lexical_reservation_clear,
    require_reserved_paths_clear,
)
from benchmarks._archive_limits import ArchiveLimits, ExpansionBudget
from benchmarks._archive_members import member_data, require_supported_compression
from benchmarks._archive_preflight import ArchiveLayout, preflight_archive
from benchmarks._archive_publication import StagedOutput, publish_staged_outputs
from benchmarks._archive_root import create_output_root
from benchmarks._archive_stream import stream_member_to_disk
from benchmarks._archive_verify import verify_path_chain
from benchmarks._artefact_lock import LOCK_FILENAME, LockReservation
from benchmarks._artefact_lock_handle import LockedOutput, output_directory_lock_handle
from benchmarks._artefact_ranges import _member_data_end, _parser_archive_bytes
from benchmarks._artefact_staging import (
    STAGING_PREFIX,
    StagingArea,
    staging_area,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

type TokenFactory = cabc.Callable[[int], str]  # basename source, n hex chars

_DEFAULT_ARCHIVE_LIMITS = ArchiveLimits()


def _open_zip(source: typ.IO[bytes]) -> zipfile.ZipFile:
    """Open an archive through the extractor's own construction seam."""
    return zipfile.ZipFile(source)


def _require_archive_member_count(
    members: cabc.Sequence[zipfile.ZipInfo],
    *,
    limits: ArchiveLimits,
) -> None:
    """Reject an archive that declares more members than the ceiling."""
    if len(members) > limits.max_members:
        msg = (
            f"archive declares {len(members)} members, exceeding "
            f"the limit of {limits.max_members}"
        )
        raise ValueError(msg)


def _require_declared_expanded_size(
    members: cabc.Sequence[zipfile.ZipInfo],
    *,
    limits: ArchiveLimits,
) -> None:
    """Reject members whose declared expanded sizes exceed the ceilings."""
    # The central directory is advisory: a crafted archive can understate these
    # sizes. This pass rejects cheaply when the declaration is already too
    # large, and ExpansionBudget rejects an understated expansion while
    # streaming.
    declared_total = 0
    for member in members:
        require_supported_compression(member)
        if member.file_size > limits.max_member_bytes:
            msg = (
                f"archive member {member.filename!r} declares "
                f"{member.file_size} expanded bytes, exceeding the limit of "
                f"{limits.max_member_bytes}"
            )
            raise ValueError(msg)
        declared_total += member.file_size
    if declared_total > limits.max_total_bytes:
        msg = (
            f"archive declares {declared_total} expanded bytes, exceeding "
            f"the limit of {limits.max_total_bytes}"
        )
        raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class _ArchiveContents:
    """Validated archive bytes, members, planned layout, and preflight bounds."""

    archive_bytes: bytes
    members: cabc.Sequence[zipfile.ZipInfo]
    planned: cabc.Sequence[MemberPath]
    layout: ArchiveLayout
    limits: ArchiveLimits


def _resolve_output_directory(output_dir: pth.Path) -> pth.Path:
    """Resolve a caller-supplied destination to the directory it names."""
    # A symlink at the destination is the caller's own choice, not a concurrent
    # swap, so it is followed once here; everything after this point is
    # descriptor-relative and refuses a link.
    try:
        return output_dir.resolve()
    except RuntimeError as exc:
        # Python 3.12 raises RuntimeError for a symlink loop rather than
        # OSError; report the invalid destination rather than the interpreter
        # detail.
        msg = f"output directory is a symlink loop: {output_dir}"
        raise ValueError(msg) from exc


def _require_single_component(value: str, *, source: str) -> None:
    """Reject an injected basename that is not one path component."""
    if value in {"", ".", ".."} or "/" in value:
        msg = f"{source} returned a non-component basename: {value!r}"
        raise ValueError(msg)


@contextmanager
def _prepared_output_root(
    output_dir: pth.Path,
) -> cabc.Iterator[tuple[pth.Path, int]]:
    """Resolve the destination and create it, yielding it with its descriptor."""
    if ".." in output_dir.parts:
        msg = f"output directory path must not contain parent traversal: {output_dir}"
        raise ValueError(msg)
    output_root = _resolve_output_directory(output_dir)
    # The created root stays open until the lock context takes over, so no
    # path lookup can substitute a different directory in between.
    with create_output_root(output_root) as prepared:
        yield output_root, prepared


class _DiscardingSink:
    """Accept and discard streamed bytes after they are validated."""

    @staticmethod
    def write(chunk: bytes, /) -> int:
        """Discard *chunk* and report it as written."""
        return len(chunk)


@dc.dataclass(slots=True)
class _MemberStager:
    """Stream one archive member into the pinned staging payload directory."""

    contents: _ArchiveContents
    payload_fd: int
    target: OutputTarget
    budget: ExpansionBudget
    staging: StagingArea
    tokens: TokenFactory

    def stage(
        self, member: zipfile.ZipInfo, member_path: MemberPath
    ) -> StagedOutput | None:
        """Stage a file member, or return ``None`` for a directory record."""
        compressed = member_data(
            self.contents.archive_bytes,
            member,
            data_end=_member_data_end(
                self.contents.members,
                member,
                directory_start=self.contents.layout.directory_start,
            ),
        )
        if member_path.is_directory:
            # Stream a directory record's payload through the same bounded
            # reader, discarding it, so a corrupt directory entry rejects the
            # archive before any sibling file is published.
            stream_member_to_disk(compressed, member, _DiscardingSink(), self.budget)
            return None
        destination = self.target.root.joinpath(*member_path.parts)
        payload_name = self.tokens(16)
        _require_single_component(payload_name, source="token_factory")
        descriptor = open_payload_file(self.payload_fd, payload_name)
        # Record ownership only after exclusive creation succeeds, so a
        # pre-existing file with this generated name is never cleaned up.
        self.staging.owned.append(payload_name)
        # The extraction owns the descriptor for its whole life; the stream
        # borrows it (`closefd=False`), so a buffered-construction failure
        # cannot close it behind this context and leave a double close.
        with (
            closing_descriptor(descriptor),
            open_file_descriptor(descriptor, mode="wb") as sink,
        ):
            stream_member_to_disk(compressed, member, sink, self.budget)
        return StagedOutput(
            destination=destination,
            payload_parts=(payload_name,),
        )

    def stage_all(self) -> tuple[StagedOutput, ...]:
        """Stage every file member in archive order."""
        outputs: list[StagedOutput] = []
        for member, member_path in zip(
            self.contents.members,
            self.contents.planned,
            strict=True,
        ):
            staged = self.stage(member, member_path)
            if staged is not None:
                outputs.append(staged)
        return tuple(outputs)


def _publish_archive(
    contents: _ArchiveContents,
    *,
    output_root: pth.Path,
    locked: LockedOutput,
    token_factory: TokenFactory,
) -> tuple[StagedOutput, ...]:
    """Stage and publish validated archive contents under the held lock."""
    verify_path_chain(output_root, identity(locked.descriptor))
    target = OutputTarget(
        root=output_root,
        reservation=locked.reservation,
    )
    require_reserved_paths_clear(target=target, members=contents.planned)
    with staging_area(locked.descriptor, token_factory=token_factory) as staging:
        stager = _MemberStager(
            contents=contents,
            payload_fd=staging.payload_fd,
            target=target,
            budget=ExpansionBudget(limits=contents.limits),
            staging=staging,
            tokens=token_factory,
        )
        outputs = stager.stage_all()
        publish_staged_outputs(
            outputs,
            output_root=output_root,
            output_fd=locked.descriptor,
            payload_fd=staging.payload_fd,
        )
    return outputs


@contextmanager
def _validated_contents(
    archive_bytes: bytes, limits: ArchiveLimits
) -> cabc.Iterator[_ArchiveContents]:
    """Yield validated contents after every archive-side check."""
    layout = preflight_archive(archive_bytes, max_members=limits.max_members)
    try:
        archive = _open_zip(io.BytesIO(_parser_archive_bytes(archive_bytes, layout)))
    except UnicodeDecodeError as exc:
        msg = "archive central directory contains an undecodable name"
        raise zipfile.BadZipFile(msg) from exc
    with archive:
        members = archive.infolist()
        _require_archive_member_count(members, limits=limits)
        _require_declared_expanded_size(members, limits=limits)
        yield _ArchiveContents(
            archive_bytes=archive_bytes,
            members=members,
            planned=plan_member_paths(member.orig_filename for member in members),
            layout=layout,
            limits=limits,
        )


def _require_contents_containable(
    contents: _ArchiveContents,
    *,
    output_dir: pth.Path,
) -> None:
    """Run the lexical checks that need no output root."""
    # The reservation check is purely lexical, so it runs before the output
    # directory is created. The resolved-alias check still runs under the lock,
    # once destinations exist.
    require_lexical_reservation_clear(
        reservation=LockReservation(
            names=(LOCK_FILENAME,),
            windows=sys.platform == "win32",
        ),
        members=contents.planned,
    )
    require_directory_records_resolvable(
        output_dir=output_dir,
        members=contents.planned,
    )
    _require_staging_namespace_clear(contents.planned)


def _require_staging_namespace_clear(members: cabc.Iterable[MemberPath]) -> None:
    """Reject a member that would share a path with the staging tree.

    The staging basename is generated, but an injected token source can make it
    collide with a planned destination. A member beneath the staging prefix
    could then be its own staged payload, and cleanup would delete the file
    extraction just reported as published.

    Raises
    ------
    ValueError
        If a member's first component claims the staging prefix.
    """
    for member in members:
        if member.parts and member.parts[0].startswith(STAGING_PREFIX):
            msg = (
                f"archive member {member.archive_name!r} claims the reserved "
                f"staging path prefix {STAGING_PREFIX!r}"
            )
            raise ValueError(msg)


def extract_artefact_archive(
    *,
    archive_bytes: bytes,
    output_dir: pth.Path,
    limits: ArchiveLimits = _DEFAULT_ARCHIVE_LIMITS,
    token_factory: TokenFactory = secrets.token_hex,
) -> tuple[pth.Path, ...]:
    """Extract a downloaded artefact zip into *output_dir* safely.

    Extraction is POSIX-only. It anchors every directory operation to a
    descriptor with ``dir_fd``, ``O_DIRECTORY``, and ``O_NOFOLLOW``, and a
    platform that lacks them is refused before any output exists rather than
    falling back to path-based writes that cannot be contained.

    Parameters
    ----------
    archive_bytes : bytes
        Raw bytes of the downloaded artefact ZIP archive.
    output_dir : pathlib.Path
        Destination directory into which archive members are extracted. It must
        not contain a ``..`` component; a destination symlink is resolved once.
    limits : ArchiveLimits
        Expanded-size and member-count ceilings enforced during extraction.
    token_factory : collections.abc.Callable[[int], str]
        Source of the generated staging and payload basenames. The default at
        the composition root is ``secrets.token_hex``; inject a deterministic
        source in tests instead of reading randomness a second way.

    Returns
    -------
    tuple[pathlib.Path, ...]
        The paths of the files written during extraction, in archive order.

    Raises
    ------
    RuntimeError
        If the platform lacks anchored directory operations. Nothing is
        created.
    ValueError
        If *output_dir* contains a ``..`` component, an injected basename is
        not a single component, or a member name escapes *output_dir*,
        contains a NUL or backslash,
        uses a non-portable or ambiguous spelling, claims the reserved lock
        entry, or the archive exceeds a member-count or expanded-byte ceiling.
        The lexical, member-count, and declared-size checks run before the
        output directory exists; header and CRC checks run while staging.
        Nothing is published until every member has validated.
    zipfile.BadZipFile
        If *archive_bytes* is not a valid ZIP archive. Nothing is published.
    OSError
        If the output-directory lock cannot be acquired or publication fails.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these for the public contract.
    require_operations()
    # Lexical validation, the member-count ceiling, and the declared-size
    # ceiling run before the output directory is created. Local-header and CRC
    # checks run while staging, which is still before publication.
    with _validated_contents(archive_bytes, limits) as contents:
        _require_contents_containable(contents, output_dir=output_dir)
        # The prepared root descriptor is held across the lock acquisition, so
        # no path lookup can substitute a different directory in between. The
        # lock then spans the reservation checks, staging, every publication
        # move, and staging cleanup so cooperating extractors cannot interleave.
        prepared_root = _prepared_output_root(output_dir)
        with prepared_root as (output_root, prepared):
            lock_handle = output_directory_lock_handle(output_root, prepared=prepared)
            with lock_handle as locked:
                outputs = _publish_archive(
                    contents,
                    output_root=output_root,
                    locked=locked,
                    token_factory=token_factory,
                )
    return tuple(output.destination for output in outputs)
