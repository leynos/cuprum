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

import secrets
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_fs import (
    close_descriptor,
    identity,
    remove_entry,
    remove_owned_entries,
)
from benchmarks._archive_manifest_directory import remove_manifest_directory
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._artefact_staging_create import (
    PAYLOAD_DIRECTORY_NAME,
    StagingArea,
    note_cleanup_failure,
    open_staging_tree,
)

__all__ = [
    "STAGING_PREFIX",
    "StagingArea",
    "require_staging_namespace_clear",
    "staging_area",
]

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_layout import MemberPath
    from benchmarks._archive_naming import TokenFactory

#: Prefix of the private staging entry's generated basename.
STAGING_PREFIX = ".artefact-"
_STAGING_PREFIX = STAGING_PREFIX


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
    except OSError as cleanup_error:
        error.add_note(f"staging files could not be removed: {cleanup_error}")
    # The manifest directory is cleaned independently: an obsolete manifest
    # must not survive a payload unlink error that the staging tree still
    # allows us to remove.
    try:
        remove_manifest_directory(
            area.staging_fd,
            expected=area.manifest_identity,
        )
    except OSError as cleanup_error:
        error.add_note(
            f"staging recovery manifests could not be removed: {cleanup_error}"
        )
    try:
        _remove_staging_entry(area)
    except OSError as cleanup_error:
        error.add_note(f"staging directory entry could not be removed: {cleanup_error}")


def _cleanup_after_success(area: StagingArea) -> None:
    """Remove the private staging tree, reporting any failure."""
    remove_owned_entries(area.payload_fd, area.owned)
    _remove_payload_entry(area)
    remove_manifest_directory(
        area.staging_fd,
        expected=area.manifest_identity,
    )
    _remove_staging_entry(area)


@contextmanager
def staging_area(
    root_fd: int,
    *,
    token_factory: TokenFactory = secrets.token_hex,
) -> cabc.Generator[StagingArea, None, None]:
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
    area = open_staging_tree(root_fd, _staging_name(token_factory))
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


def _staging_name(token_factory: TokenFactory) -> str:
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
    """Close staged inode pins and staging descriptors, reporting failures once.

    *primary* is the extraction or cleanup error already in flight, captured by
    the caller. ``sys.exception()`` is deliberately not consulted: inside an
    ``except`` block it reports the close error itself, which would hide the
    failure.
    """
    descriptors = (*area.writer_pins, area.payload_fd, area.staging_fd)
    failures = [
        failure
        for descriptor in descriptors
        if (failure := _try_close(descriptor)) is not None
    ]
    area.writer_pins.clear()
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
            note_cleanup_failure(primary, "descriptor", failure)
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
