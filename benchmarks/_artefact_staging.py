"""Private staging lifecycle for benchmark artefact extraction.

A staging area is created under the pinned output root, holds the staged
payloads, and is removed before the extraction returns. Cleanup removes only
the entries this extraction created, so an unrelated entry placed in the
private staging tree is left alone.

Removal is best effort, not a guarantee. A directory whose identity cannot be
established is deliberately left in place, and a removal that fails is reported
rather than retried: the staging and payload directories can therefore outlive
the extraction, and the failure is surfaced rather than swallowed. A setup
failure cleans up what it created and preserves the original error, attaching
any cleanup failure as a note.

Creation and the extractor's first `open` are separate calls, so a writer
already inside the private staging directory could race them; that window is
outside the concurrency guarantee.
"""

from __future__ import annotations

import dataclasses as dc
import secrets
import typing as typ
from contextlib import contextmanager, suppress

from benchmarks._archive_fs import (
    close_descriptor,
    identity,
    mkdir_entry,
    open_directory_child,
    remove_entry,
    remove_owned_entries,
)
from benchmarks._archive_manifests import (
    MANIFEST_DIRECTORY_NAME,
    remove_manifest_directory,
)
from benchmarks._archive_recovery import RollbackIncompleteError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_layout import MemberPath

#: Prefix of the private staging entry's generated basename.
STAGING_PREFIX = ".artefact-"
_STAGING_PREFIX = STAGING_PREFIX
_STAGING_MODE = 0o700
PAYLOAD_DIRECTORY_NAME = "payload"


@dc.dataclass(slots=True)
class StagingArea:
    """Pinned descriptors and the payload entries this extraction created.

    Attributes
    ----------
    root_fd : int
        Pinned output-root descriptor.
    name : str
        Basename of the staging entry below the output root.
    staging_fd : int
        Descriptor for the staging directory.
    payload_fd : int
        Descriptor for the payload directory inside the staging tree.
    owned : list[str]
        Basenames of the payload files this extraction created. Cleanup removes
        exactly these, so a file another writer placed in the private staging
        directory is never removed.
    """

    root_fd: int
    name: str
    staging_fd: int
    payload_fd: int
    owned: list[str] = dc.field(default_factory=list)

    def retire(self, name: str) -> None:
        """Stop treating *name* as owned once its staged entry has moved.

        The staged basename is vacant after publication renames it away, so a
        file that later appears there is not this extraction's to remove.
        """
        with suppress(ValueError):
            self.owned.remove(name)


def _remove_staging_entry(area: StagingArea) -> None:
    """Remove the staging entry only while it still names the owned directory."""
    remove_entry(area.root_fd, area.name, expected=identity(area.staging_fd))


def _remove_payload_entry(area: StagingArea) -> None:
    """Remove the payload directory once its owned files are gone."""
    remove_entry(
        area.staging_fd,
        PAYLOAD_DIRECTORY_NAME,
        expected=identity(area.payload_fd),
    )


def _cleanup_after_failure(area: StagingArea, error: BaseException) -> None:
    """Best-effort removal that preserves the extraction error."""
    try:
        remove_owned_entries(area.payload_fd, area.owned)
        _remove_payload_entry(area)
        remove_manifest_directory(area.staging_fd, MANIFEST_DIRECTORY_NAME)
    except OSError as cleanup_error:
        error.add_note(f"staging files could not be removed: {cleanup_error}")
    try:
        _remove_staging_entry(area)
    except OSError as cleanup_error:
        error.add_note(f"staging directory entry could not be removed: {cleanup_error}")


def _cleanup_after_success(area: StagingArea) -> None:
    """Remove the private staging tree, reporting any failure."""
    remove_owned_entries(area.payload_fd, area.owned)
    _remove_payload_entry(area)
    remove_manifest_directory(area.staging_fd, MANIFEST_DIRECTORY_NAME)
    _remove_staging_entry(area)


def _close_preserving(error: BaseException, descriptor: int) -> None:
    """Close *descriptor*, noting a failure instead of replacing *error*."""
    try:
        close_descriptor(descriptor)
    except OSError as close_error:
        error.add_note(f"descriptor {descriptor} could not be closed: {close_error}")


def _note_cleanup_failure(error: BaseException, action: str, failure: OSError) -> None:
    """Attach a cleanup failure to the primary error as a note."""
    error.add_note(f"staging {action} could not be removed: {failure}")


def _create_staging_entry(root_fd: int, name: str) -> int:
    """Create the staging directory and return its descriptor.

    One open serves both creation and later use, so no second lookup can pick
    up a substituted directory at the same name.

    Returns
    -------
    int
        Descriptor for the created staging directory.

    Raises
    ------
    OSError
        If creation or the single open fails. An entry whose ownership cannot
        be established is left in place with a note.
    """
    mkdir_entry(root_fd, name, mode=_STAGING_MODE)
    try:
        return open_directory_child(root_fd, name)
    except OSError as error:
        error.add_note(
            f"staging directory entry {name!r} was created but its ownership "
            "could not be verified; it has been left in place"
        )
        raise


def _open_created_payload(staging_fd: int) -> int:
    """Open the payload directory this call just created."""
    return open_directory_child(staging_fd, PAYLOAD_DIRECTORY_NAME)


def _remove_staging_entry_if_owned(
    root_fd: int,
    name: str,
    expected: tuple[int, int],
    error: BaseException,
) -> None:
    """Remove the staging entry only while it still matches *expected*."""
    try:
        remove_entry(root_fd, name, expected=expected)
    except OSError as cleanup_error:
        _note_cleanup_failure(error, "directory entry", cleanup_error)


def _remove_payload_entry_if_owned(
    staging_fd: int,
    expected: tuple[int, int] | None,
    error: BaseException,
) -> None:
    """Remove the payload entry only while it still matches *expected*.

    *expected* is the identity observed on the descriptor this extraction
    opened immediately after creating the entry. When it is ``None`` the
    extraction never established ownership, so the entry is left in place and
    the uncertainty is noted.
    """
    if expected is None:
        _note_cleanup_failure(
            error,
            "payload directory (ownership unverified)",
            OSError("payload entry ownership could not be established"),
        )
        return
    try:
        remove_entry(
            staging_fd,
            PAYLOAD_DIRECTORY_NAME,
            expected=expected,
        )
    except OSError as cleanup_error:
        _note_cleanup_failure(error, "payload directory", cleanup_error)


def _open_staging_tree(root_fd: int, name: str) -> StagingArea:
    """Create and open the staging and payload descriptors.

    The payload directory is created and opened once; its descriptor both
    proves ownership and serves as the staging payload handle. Opening it a
    second time to observe its identity would drop an open failure that the
    first open did not report.

    Returns
    -------
    StagingArea
        Descriptors for the created staging and payload directories.

    Raises
    ------
    OSError
        If a directory cannot be created, opened, or identified. Entries whose
        ownership cannot be established are left in place with a note.
    """  # ruff: ignore[docstring-extraneous-exception] - cleanup errors are noted.
    staging_fd = _create_staging_entry(root_fd, name)
    try:
        expected = identity(staging_fd)
    except BaseException as error:
        error.add_note(
            f"staging directory entry {name!r} has an unverified identity; "
            "it has been left in place"
        )
        _close_preserving(error, staging_fd)
        raise
    payload_fd: int | None = None
    payload_expected: tuple[int, int] | None = None
    payload_created = False
    try:
        mkdir_entry(staging_fd, PAYLOAD_DIRECTORY_NAME, mode=_STAGING_MODE)
        payload_created = True
        payload_fd = _open_created_payload(staging_fd)
        payload_expected = identity(payload_fd)
    except BaseException as error:
        if payload_fd is not None:
            # The identity was never established, so the entry stays, but the
            # descriptor this extraction opened is still its to close.
            _close_preserving(error, payload_fd)
        # Only a payload entry that was actually created can be unverified; a
        # failed `mkdir` leaves nothing to describe.
        if payload_created:
            _remove_payload_entry_if_owned(staging_fd, payload_expected, error)
        _remove_staging_entry_if_owned(root_fd, name, expected, error)
        _close_preserving(error, staging_fd)
        raise
    return StagingArea(root_fd, name, staging_fd, payload_fd)


@contextmanager
def staging_area(
    root_fd: int,
    *,
    token_factory: cabc.Callable[[int], str] = secrets.token_hex,
) -> cabc.Iterator[StagingArea]:
    """Create a private staging tree under the pinned output root.

    Parameters
    ----------
    root_fd : int
        Pinned output-root descriptor.
    token_factory : collections.abc.Callable[[int], str]
        Source of the staging entry's random suffix. The default is
        ``secrets.token_hex``; tests inject a deterministic source rather than
        stubbing the module's randomness.

    Yields
    ------
    StagingArea
        Descriptors for the staging and payload directories.

    Raises
    ------
    ValueError
        If *token_factory* returns a value that is not one path component.
    RollbackIncompleteError
        Re-raised without cleanup, so the staging tree and its recovery
        manifests survive for manual recovery.
    OSError
        If the staging tree cannot be created, or cleanup fails on the
        success path. On the failure path a cleanup error is attached as a
        note to the original extraction error instead of replacing it.
    """  # ruff: ignore[docstring-extraneous-exception] - cleanup errors are preserved.
    area = _open_staging_tree(root_fd, _staging_name(token_factory))
    primary: BaseException | None = None
    try:
        try:
            yield area
        except BaseException as body_error:
            primary = _clean_up_body_failure(area, body_error)
            raise
        try:
            _cleanup_after_success(area)
        except BaseException as cleanup_error:
            # A cleanup failure on the success path is also in flight, so a
            # later close failure is reported as a note rather than replacing it.
            primary = cleanup_error
            raise
    finally:
        _close_area(area, primary)


def _staging_name(token_factory: cabc.Callable[[int], str]) -> str:
    """Return the staging entry's basename, rejecting a non-component suffix.

    Returns
    -------
    str
        The generated staging basename.

    Raises
    ------
    ValueError
        If *token_factory* returns a value that is not one path component.
    """
    suffix = token_factory(8)
    if not suffix or "/" in suffix:
        msg = f"token_factory returned a non-component suffix: {suffix!r}"
        raise ValueError(msg)
    return f"{_STAGING_PREFIX}{suffix}"


def _clean_up_body_failure(
    area: StagingArea,
    error: BaseException,
) -> BaseException:
    """Clean up after a failed body, returning the error to report later.

    A rollback that could not settle every destination has already refreshed
    the recovery manifest, so the staging tree is the operator's only record
    and is retained whole. Any other failure is cleaned up, with cleanup
    problems attached to the original error rather than replacing it.

    Returns
    -------
    BaseException
        The error already in flight, for the descriptor close to report
        against.
    """
    if isinstance(error, RollbackIncompleteError):
        return error
    _cleanup_after_failure(area, error)
    return error


def _close_area(area: StagingArea, primary: BaseException | None) -> None:
    """Close both staging descriptors, reporting a close failure exactly once.

    *primary* is the extraction or cleanup error already in flight, captured by
    the caller. ``sys.exception()`` is deliberately not consulted: inside an
    ``except`` block it reports the close error itself, which would hide the
    failure.
    """
    failures = [
        failure
        for descriptor in (area.payload_fd, area.staging_fd)
        if (failure := _try_close(descriptor)) is not None
    ]
    _report_close_failures(failures, primary)


def _try_close(descriptor: int) -> OSError | None:
    """Close *descriptor*, returning a close failure instead of raising it."""
    try:
        close_descriptor(descriptor)
    except OSError as close_error:
        return close_error
    return None


def _report_close_failures(
    failures: list[OSError],
    primary: BaseException | None,
) -> None:
    """Attach each close failure to *primary*, or raise the first when none."""
    if primary is not None:
        for failure in failures:
            _note_cleanup_failure(primary, "descriptor", failure)
    elif failures:
        raise failures[0]


def require_staging_namespace_clear(members: cabc.Iterable[MemberPath]) -> None:
    """Reject a member that would share a path with the staging tree.

    The staging basename is generated, but an injected token source can make it
    collide with a planned destination. A member beneath the staging prefix
    could then be its own staged payload, and cleanup would delete the file
    extraction just reported as published.

    Raises
    ------
    ValueError
        If a member's first component claims the staging prefix. The comparison
        folds case, because a case-insensitive volume resolves the uppercase
        spelling to the same directory.
    """
    folded_prefix = STAGING_PREFIX.casefold()
    for member in members:
        if member.parts and member.parts[0].casefold().startswith(folded_prefix):
            msg = (
                f"archive member {member.archive_name!r} claims the reserved "
                f"staging path prefix {STAGING_PREFIX!r}"
            )
            raise ValueError(msg)
