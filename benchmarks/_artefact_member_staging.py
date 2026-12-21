"""Staging of validated benchmark artefact members.

Every file member is streamed into the private payload directory under the
pinned staging descriptor, and a directory record's payload is streamed and
discarded through the same bounded reader. Nothing here touches a destination:
staging finishes before the publication transaction starts, so a rejected
member cannot leave a partially published set.

The payload basenames are generated and recorded in the staging area before any
destination is backed up or replaced, which keeps cleanup ownership exact.
"""

from __future__ import annotations

import dataclasses as dc
import os
import stat
import typing as typ

from benchmarks._archive_fs import closing_descriptor, open_file_descriptor
from benchmarks._archive_leaf import open_payload_file
from benchmarks._archive_limits import ExpansionBudget
from benchmarks._archive_members import member_data
from benchmarks._archive_publication import StagedOutput
from benchmarks._archive_state import _FileSignature
from benchmarks._archive_stream import stream_member_to_disk
from benchmarks._artefact_ranges import _member_data_end

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import zipfile

    from benchmarks._archive_layout import MemberPath, OutputTarget
    from benchmarks._archive_limits import ArchiveLimits
    from benchmarks._archive_preflight import ArchiveLayout
    from benchmarks._archive_state import _PublishRecord
    from benchmarks._artefact_staging import StagingArea

type TokenFactory = cabc.Callable[[int], str]  # basename source, n hex chars

#: Mode requested for a staged payload. The staged file is renamed onto its
#: destination, so this mode survives publication; 0o666 before the umask gives
#: a new destination the same permissions a plain file creation would.
_PAYLOAD_MODE = 0o666


@dc.dataclass(frozen=True, slots=True)
class StagingContents:
    """Validated archive bytes, members, planned layout, and preflight bounds.

    Attributes
    ----------
    archive_bytes : bytes
        Raw archive bytes the members are read from.
    members : collections.abc.Sequence[zipfile.ZipInfo]
        Central-directory records in archive order.
    planned : collections.abc.Sequence[MemberPath]
        Validated destination paths in archive order.
    layout : benchmarks._archive_preflight.ArchiveLayout
        Preflight result bounding each member's data region.
    limits : benchmarks._archive_limits.ArchiveLimits
        Expanded-size and member-count ceilings.
    """

    archive_bytes: bytes
    members: cabc.Sequence[zipfile.ZipInfo]
    planned: cabc.Sequence[MemberPath]
    layout: ArchiveLayout
    limits: ArchiveLimits


class _DiscardingSink:
    """Accept and discard streamed bytes after they are validated."""

    @staticmethod
    def write(chunk: bytes, /) -> int:
        """Discard *chunk* and report it as written."""
        return len(chunk)


def _close_noting(sink: typ.IO[bytes], primary: BaseException) -> None:
    """Close *sink*, noting a failure on *primary* rather than raising it."""
    try:
        sink.close()
    except OSError as exc:
        primary.add_note(f"staged stream close failed: {exc}")


def _require_single_component(value: str, *, source: str) -> None:
    """Reject an injected basename that is not one path component."""
    if value in {"", ".", ".."} or "/" in value:
        msg = f"{source} returned a non-component basename: {value!r}"
        raise ValueError(msg)


@dc.dataclass(slots=True)
class _MemberStager:
    """Stream one archive member into the pinned staging payload directory."""

    contents: StagingContents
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
        descriptor = open_payload_file(
            self.payload_fd, payload_name, mode=_PAYLOAD_MODE
        )
        self.staging.owned.append(payload_name)  # after exclusive creation
        # Borrowed `closefd=False` keeps a failed flush from replacing the error.
        with closing_descriptor(descriptor):
            sink = open_file_descriptor(descriptor, mode="wb")
            try:
                stream_member_to_disk(compressed, member, sink, self.budget)
                sink.flush()
                os.fsync(sink.fileno())
                file_status = os.fstat(descriptor)
                self.staging.pin_writer(descriptor)
            except BaseException as stream_error:
                _close_noting(sink, stream_error)
                raise
            sink.close()
        return StagedOutput(
            destination=destination,
            payload_parts=(payload_name,),
            staged_identity=(file_status.st_dev, file_status.st_ino),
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


@dc.dataclass(frozen=True, slots=True)
class StagingContext:
    """The pinned staging target each member is written into.

    Attributes
    ----------
    payload_fd : int
        Pinned descriptor for the private staging payload directory.
    target : benchmarks._archive_layout.OutputTarget
        Resolved output root the destinations are derived from.
    staging : benchmarks._artefact_staging.StagingArea
        Staging area that records each created payload basename.
    tokens : TokenFactory
        Source of the generated payload basenames.
    """

    payload_fd: int
    target: OutputTarget
    staging: StagingArea
    tokens: TokenFactory


def stage_contents(
    contents: StagingContents,
    *,
    context: StagingContext,
) -> tuple[StagedOutput, ...]:
    """Stage every file member, returning the payloads to publish.

    Parameters
    ----------
    contents : StagingContents
        Validated archive contents to stage.
    context : StagingContext
        The pinned staging descriptors and basename source.

    Returns
    -------
    tuple[StagedOutput, ...]
        The staged payloads in archive order.

    Raises
    ------
    ValueError
        If an injected basename is not a single path component, or a member's
        expanded size exceeds its per-member or aggregate ceiling.
    OSError
        If a payload cannot be created, written, or flushed to disk.
    zipfile.BadZipFile
        If a member's declared size, CRC, or compressed stream is invalid.
    """  # ruff: ignore[docstring-extraneous-exception] - the caller surfaces these.
    stager = _MemberStager(
        contents=contents,
        payload_fd=context.payload_fd,
        target=context.target,
        budget=ExpansionBudget(limits=contents.limits),
        staging=context.staging,
        tokens=context.tokens,
    )
    return stager.stage_all()


def record_staged_signatures(
    outputs: cabc.Sequence[StagedOutput],
    *,
    payload_fd: int,
    record: _PublishRecord,
) -> None:
    """Record each staged payload's pre-publication signature and identity.

    This is the signature observed before publication. Commit may apply a
    replaced destination's mode before renaming the payload, so the published
    file's ownership signature is refreshed by commit; this observation is
    not necessarily the signature the destination finally carries. The
    device and inode identity recorded beside it lets commit reject a staged
    entry replaced before its rename.

    Parameters
    ----------
    outputs : collections.abc.Sequence[StagedOutput]
        Staged payloads whose signatures are recorded.
    payload_fd : int
        Borrowed descriptor for the private payload directory.
    record : _PublishRecord
        Publication record receiving each staged destination's signature.

    Raises
    ------
    OSError
        If a staged payload cannot be inspected. Its descriptor-relative stat
        reports only the basename, so the destination is attached.
    """  # ruff: ignore[docstring-extraneous-exception] - the caller surfaces this.
    for output in outputs:
        signature, observed = _staged_observation(
            output,
            payload_fd=payload_fd,
        )
        record.staged[output.destination] = signature
        record.staged_identities[output.destination] = observed


def _staged_observation(
    output: StagedOutput,
    *,
    payload_fd: int,
) -> tuple[_FileSignature, tuple[int, int]]:
    """Return a staged signature after matching its writing descriptor identity."""
    try:
        status = os.stat(
            output.payload_parts[-1], dir_fd=payload_fd, follow_symlinks=False
        )
    except OSError as exc:
        exc.add_note(f"while recording the staged payload for {output.destination}")
        raise
    observed = (status.st_dev, status.st_ino)
    if observed != output.staged_identity:
        msg = f"staged payload changed after writing: {output.destination}"
        raise ValueError(msg)
    return (
        _FileSignature(
            status.st_ino,
            status.st_size,
            status.st_mtime_ns,
            stat.S_IMODE(status.st_mode),
        ),
        observed,
    )
