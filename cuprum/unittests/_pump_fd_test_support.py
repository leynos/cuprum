"""Owned-pipe fixture for pump tests that exercise descriptor seams."""

from __future__ import annotations

import contextlib
import os
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def duplicate_state_fds(reader_fd: int, writer_fd: int) -> tuple[int, int]:
    """Duplicate fixture-owned descriptors for completion-owned pump state.

    Parameters
    ----------
    reader_fd : int
        Fixture-owned reader descriptor.
    writer_fd : int
        Fixture-owned writer descriptor.

    Returns
    -------
    tuple[int, int]
        Duplicated reader and writer descriptors that the pump state closes.

    Raises
    ------
    OSError
        If either descriptor cannot be duplicated.
    """
    state_reader_fd = os.dup(reader_fd)
    try:
        state_writer_fd = os.dup(writer_fd)
    except OSError:
        os.close(state_reader_fd)
        raise
    return state_reader_fd, state_writer_fd


@contextlib.contextmanager
def owned_fds() -> cabc.Generator[tuple[int, int], None, None]:
    """Yield a private pipe's descriptors, closing both on exit.

    The pump seams are doubled out in every path that uses this helper, but
    only by convention: ``_pause_reader_transport`` reports ``may_hand_off=True``
    for a reader with no transport, so a caller that forgets one patch reaches
    ``_BlockingModeGuard.engage`` for real. Against descriptors 1 and 2 that is
    an ``fcntl`` on the test runner's own stdout and stderr, and the damage
    surfaces far from here. Descriptors this helper owns make the same mistake
    harmless.

    Yields
    ------
    tuple[int, int]
        Reader and writer descriptors for a private pipe.
    """
    reader_fd, writer_fd = os.pipe()
    try:
        yield reader_fd, writer_fd
    finally:
        for fd in (reader_fd, writer_fd):
            # The Rust pump closes the writer on return, so a real hand-off may
            # already have taken one of these.
            with contextlib.suppress(OSError):
                os.close(fd)
