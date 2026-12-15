"""The supervisor's process-wide signal dispositions and stream hygiene.

The supervisor is a small, stdlib-only process whose only job is to start a
command, wait for it, and clean up its subtree. Three pieces of process-wide
state have to be arranged before that loop can run and undone when it ends:
the ``SIGTERM``/``SIGINT``/``SIGHUP`` handlers that ask for cleanup, the
``SIGCHLD`` disposition and wake-up pipe that make a signal interrupt the
``select``, and the inherited copies of the command's standard descriptors.

They live here, apart from the supervision loop, because they are the one part
of the supervisor that is *global* rather than local to one run: installing
them twice, or restoring them early, is a defect the loop cannot detect. Keeping
them in one module with one installer and one restorer gives that pair a single
owner.

The same module owns the last-resort reclaim of a command a failed supervision
would otherwise leave running: it is the sibling of the dispositions, since both
decide how a process is made to stop rather than what the supervision loop does.

Only the standard library is imported: ``cuprum._supervise`` loads this module
in a fresh interpreter that has not run Cuprum's package initializer.
"""

from __future__ import annotations

import contextlib
import os
import signal
import typing as typ

from cuprum._supervisor_cleanup import _cleanup, _Ledger
from cuprum._supervisor_fds import _LAST_STANDARD_FD, above_standard

if typ.TYPE_CHECKING:
    import subprocess

    from cuprum._supervisor_protocol import _SpawnRequest

# Bound the last-resort wait after SIGKILLing a command whose scan failed.
_COMMAND_REAP_TIMEOUT_S = 1.0


def close_standard_streams(protected: int) -> None:
    """Release the supervisor's inherited copies of the command's streams.

    *protected* is the control channel, which must survive even on a host that
    left one of its standard descriptors closed.
    """
    for descriptor in range(_LAST_STANDARD_FD + 1):
        if descriptor == protected:
            continue
        with contextlib.suppress(OSError):
            os.close(descriptor)


def install_signal_handlers(flags: dict[str, bool]) -> int:
    """Install termination handlers and return the wake-up pipe's read end.

    The handlers only set *flags*. ``set_wakeup_fd`` writes the signal number to
    the pipe, so a signal wakes the supervisor's ``select``. ``SIGCHLD`` is
    included so a command exit wakes the wait promptly.

    Returns
    -------
    int
        The read end of the wake-up pipe.
    """
    read_fd, write_fd = os.pipe()
    # A host that left one of its standard descriptors closed can make the
    # request memfd reuse that number; after it is closed the wake-up pipe
    # would otherwise reuse the same slot and be closed by
    # ``close_standard_streams``. Keep both ends above the standard streams.
    read_fd = above_standard(read_fd)
    write_fd = above_standard(write_fd)
    os.set_blocking(write_fd, False)

    def _terminate(_number: int, _frame: object) -> None:
        """Record that a termination signal asked for cleanup."""
        flags["terminate"] = True

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, _terminate)
    signal.signal(signal.SIGCHLD, lambda _number, _frame: None)
    signal.set_wakeup_fd(write_fd)
    return read_fd


def restore_signal_handlers(wake_fd: int) -> None:
    """Restore default dispositions and close the wake-up pipe."""
    signal.set_wakeup_fd(-1)
    for number in (
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGHUP,
        signal.SIGCHLD,
    ):
        signal.signal(number, signal.SIG_DFL)
    os.close(wake_fd)


def reclaim_after_failure(
    command: subprocess.Popen[bytes] | None,
    ledger: _Ledger | None,
    request: _SpawnRequest,
) -> None:
    """Stop a command a failed supervision would otherwise leave running.

    A supervision failure must not leave a command that was already created
    running unsupervised. The ledger is the one supervision used, so a command
    it already reaped is visible here and is neither signalled again nor
    assumed alive.
    """
    if command is None or ledger is None:
        return
    with contextlib.suppress(Exception):
        _cleanup(ledger, grace=request.grace, force=True)
    if ledger.status is None:
        # Cleanup could not reap the command; it is still this supervisor's
        # child, so its pid cannot have been recycled.
        with contextlib.suppress(OSError):
            command.kill()
        with contextlib.suppress(Exception):
            command.wait(timeout=_COMMAND_REAP_TIMEOUT_S)


__all__ = [
    "close_standard_streams",
    "install_signal_handlers",
    "reclaim_after_failure",
    "restore_signal_handlers",
]
