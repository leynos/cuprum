"""Creation of the private benchmark artefact staging tree.

A staging area is created one verified component at a time below the pinned
output root: the staging directory, then the payload directory inside it. Each
entry is opened once, so the descriptor that proves ownership is also the one
later operations use; a second lookup could pick up a substitution.

Creation is separate from the lifecycle in :mod:`benchmarks._artefact_staging`
because the two fail differently. Here a setup failure cleans up whatever it
created and attaches any cleanup failure to the original error as a note. The
lifecycle module owns the normal exit, the retained tree, and the descriptor
close.

Creation and the extractor's first `open` are separate calls, so a writer
already inside the private staging directory could race them; that window is
outside the concurrency guarantee.
"""

from __future__ import annotations

import dataclasses as dc
import os
from contextlib import suppress

from benchmarks._archive_fs import (
    close_descriptor,
    identity,
    mkdir_entry,
    open_directory_child,
    open_readable_directory_child,
    remove_entry,
)

#: Permission bits for the staging and payload directories.
STAGING_MODE = 0o700
#: Name of the payload directory inside the staging tree.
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
    writer_pins : list[int]
        Duplicated file descriptors pinning each staged inode until the
        publication transaction exits, even if a payload name is replaced.
    manifest_identity : tuple[int, int] or None
        Device and inode identity of the recovery-manifest directory once this
        extraction has claimed it.
    """

    root_fd: int
    name: str
    staging_fd: int
    payload_fd: int
    owned: list[str] = dc.field(default_factory=list)
    writer_pins: list[int] = dc.field(default_factory=list)
    manifest_identity: tuple[int, int] | None = None

    def pin_writer(self, descriptor: int) -> None:
        """Keep a staged inode alive until its transaction closes.

        Parameters
        ----------
        descriptor : int
            Borrowed descriptor for the staged regular file. It remains owned
            by the caller and is not closed by this method.

        Raises
        ------
        OSError
            If the descriptor cannot be duplicated, including when the process
            has reached its open-file limit. No pin is recorded in that case.
        """  # ruff: ignore[docstring-extraneous-exception] - os.dup errors propagate.
        pinned = os.dup(descriptor)
        try:
            self.writer_pins.append(pinned)
        except BaseException as error:
            close_preserving(error, pinned)
            raise

    def claim_manifest(self, observed: tuple[int, int]) -> None:
        """Record the identity of the recovery-manifest directory this run made."""
        self.manifest_identity = observed

    def retire(self, name: str) -> None:
        """Stop treating a payload basename as owned once it has moved.

        Parameters
        ----------
        name : str
            Payload basename below the staging payload directory. After the
            rename leaves that basename vacant, a file another writer places
            there is no longer this extraction's to remove; an unknown name
            is ignored.
        """
        with suppress(ValueError):
            self.owned.remove(name)


def note_cleanup_failure(error: BaseException, action: str, failure: OSError) -> None:
    """Attach a cleanup failure to the primary error as a note.

    Parameters
    ----------
    error : BaseException
        Error already in flight; it receives the note.
    action : str
        The cleanup step named in the note.
    failure : OSError
        The cleanup failure attached to *error*.
    """
    error.add_note(f"staging {action} could not be removed: {failure}")


def close_preserving(error: BaseException, descriptor: int) -> None:
    """Close *descriptor*, noting a failure instead of replacing *error*.

    Parameters
    ----------
    error : BaseException
        Error already in flight; a close failure is attached to it as a note.
    descriptor : int
        Descriptor this extraction owns and that is closed here.
    """
    try:
        close_descriptor(descriptor)
    except OSError as close_error:
        error.add_note(f"descriptor {descriptor} could not be closed: {close_error}")


def create_staging_entry(root_fd: int, name: str) -> int:
    """Create the staging directory and return its descriptor.

    One readable open serves both creation and later use, so no second lookup
    can pick up a substituted directory at the same name and the descriptor
    can be synced when a manifest is written.

    Parameters
    ----------
    root_fd : int
        Borrowed descriptor for the pinned output root. It is not closed.
    name : str
        Single-component basename of the staging directory to create.

    Returns
    -------
    int
        A new readable descriptor for the created staging directory that the
        caller owns and must close.

    Raises
    ------
    OSError
        If creation or the single open fails. An entry whose ownership cannot
        be established is left in place with a note on the error.
    """
    mkdir_entry(root_fd, name, mode=STAGING_MODE)
    try:
        return open_readable_directory_child(root_fd, name)
    except OSError as error:
        error.add_note(
            f"staging directory entry {name!r} was created but its ownership "
            "could not be verified; it has been left in place"
        )
        raise


def open_created_payload(staging_fd: int) -> int:
    """Open the payload directory this call just created.

    Parameters
    ----------
    staging_fd : int
        Borrowed descriptor for the staging directory. It is not closed.

    Returns
    -------
    int
        A new descriptor for the payload directory that the caller owns and
        must close.

    Raises
    ------
    OSError
        If the payload directory cannot be opened without following a link.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated open raises OSError.
    return open_directory_child(staging_fd, PAYLOAD_DIRECTORY_NAME)


def remove_staging_entry_if_owned(
    root_fd: int,
    name: str,
    expected: tuple[int, int],
    error: BaseException,
) -> None:
    """Remove the staging entry only while it still matches *expected*.

    Parameters
    ----------
    root_fd : int
        Borrowed descriptor for the pinned output root.
    name : str
        Single-component staging entry name to remove.
    expected : tuple[int, int]
        Device and inode identity observed when the entry was created.
    error : BaseException
        Error already in flight; any removal failure is attached as a note and
        a mismatched entry is left in place.
    """
    try:
        remove_entry(root_fd, name, expected=expected)
    except OSError as cleanup_error:
        note_cleanup_failure(error, "directory entry", cleanup_error)


def remove_payload_entry_if_owned(
    staging_fd: int,
    expected: tuple[int, int] | None,
    error: BaseException,
) -> None:
    """Remove the payload entry only while it still matches *expected*.

    Parameters
    ----------
    staging_fd : int
        Borrowed descriptor for the staging directory.
    expected : tuple[int, int] or None
        Identity observed on the descriptor this extraction opened immediately
        after creating the entry. When it is ``None`` ownership was never
        established, so the entry is left in place and the uncertainty is
        noted on *error*.
    error : BaseException
        Error already in flight; any removal failure or unverified ownership
        is attached to it as a note.
    """
    if expected is None:
        note_cleanup_failure(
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
        note_cleanup_failure(error, "payload directory", cleanup_error)


def open_staging_tree(root_fd: int, name: str) -> StagingArea:
    """Create and open the staging and payload descriptors.

    The payload directory is created and opened once; its descriptor both
    proves ownership and serves as the staging payload handle. Opening it a
    second time to observe its identity would drop an open failure that the
    first open did not report.

    Parameters
    ----------
    root_fd : int
        Borrowed descriptor for the pinned output root. It is not closed.
    name : str
        Single-component basename of the staging directory to create.

    Returns
    -------
    StagingArea
        A staging area whose descriptors the caller owns and must close.

    Raises
    ------
    OSError
        If a directory cannot be created, opened, or identified. Entries whose
        ownership cannot be established are left in place with a note on the
        error.
    """  # ruff: ignore[docstring-extraneous-exception] - cleanup errors are noted.
    staging_fd = create_staging_entry(root_fd, name)
    try:
        expected = identity(staging_fd)
    except BaseException as error:
        error.add_note(
            f"staging directory entry {name!r} has an unverified identity; "
            "it has been left in place"
        )
        close_preserving(error, staging_fd)
        raise
    payload_fd: int | None = None
    payload_expected: tuple[int, int] | None = None
    payload_created = False
    try:
        mkdir_entry(staging_fd, PAYLOAD_DIRECTORY_NAME, mode=STAGING_MODE)
        payload_created = True
        payload_fd = open_created_payload(staging_fd)
        payload_expected = identity(payload_fd)
    except BaseException as error:
        if payload_fd is not None:
            # The identity was never established, so the entry stays, but the
            # descriptor this extraction opened is still its to close.
            close_preserving(error, payload_fd)
        # Only a payload entry that was actually created can be unverified; a
        # failed `mkdir` leaves nothing to describe.
        if payload_created:
            remove_payload_entry_if_owned(staging_fd, payload_expected, error)
        remove_staging_entry_if_owned(root_fd, name, expected, error)
        close_preserving(error, staging_fd)
        raise
    return StagingArea(root_fd, name, staging_fd, payload_fd)
