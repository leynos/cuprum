"""Staged-payload verification and mode application for publication commit.

Before a staged payload is renamed onto its destination, commit verifies that
the entry below the private payload directory is still the device and inode
recorded during staging. It applies the previous destination's mode through the
verified descriptor and syncs the staged inode so the final permissions are
durable before the rename.
"""

from __future__ import annotations

import os
import typing as typ

from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_state import _signature_of
from benchmarks._archive_walk import _ChainRequest, open_directory_chain

if typ.TYPE_CHECKING:
    from benchmarks._archive_publication import StagedOutput
    from benchmarks._archive_state import _FileSignature


def _require_staged_identity(output: StagedOutput, source_fd: int) -> None:
    """Reject a staged entry replaced after its mode was applied."""
    try:
        observed = os.stat(
            output.payload_parts[-1],
            dir_fd=source_fd,
            follow_symlinks=False,
        )
    except OSError as exc:
        exc.add_note(f"while checking staged payload {output.destination}")
        raise
    if (observed.st_dev, observed.st_ino) != output.staged_identity:
        msg = f"staged payload changed before installation: {output.destination}"
        raise ValueError(msg)


def _apply_staged_mode(
    output: StagedOutput,
    *,
    payload_fd: int,
    previous: _FileSignature | None,
    expected_identity: tuple[int, int],
) -> _FileSignature:
    """Apply *previous*'s mode to the staged inode and return its identity.

    The staged entry must still be the device and inode recorded at staging,
    so a replacement planted before publication is rejected rather than
    installed. Applying the mode before the rename means the staged inode
    carries its final permissions when it lands, and syncing after the mode
    change keeps that metadata durable before the rename.

    Returns
    -------
    _FileSignature
        Signature of the staged payload after its mode is applied.

    Raises
    ------
    ValueError
        If the staged entry is no longer the identity recorded at staging.
    """
    with open_directory_chain(
        payload_fd,
        output.payload_parts[:-1],
        request=_ChainRequest(output.destination, create=False),
    ) as source_fd:
        descriptor, _ = open_regular_at(
            source_fd,
            output.payload_parts[-1],
            destination=output.destination,
        )
        with closing_descriptor(descriptor):
            if identity(descriptor) != expected_identity:
                msg = f"staged payload changed before publication: {output.destination}"
                raise ValueError(msg)
            if previous is not None:
                os.fchmod(descriptor, previous.mode)
                os.fsync(descriptor)
            return _signature_of(os.fstat(descriptor))
