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
import dataclasses as dc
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


@dc.dataclass(frozen=True, slots=True)
class _WakeUpPipe:
    """Both ends of the wake-up pipe, so both can be released together.

    ``set_wakeup_fd`` owns a descriptor it never closes: disabling it returns
    the previous descriptor rather than releasing it. Keeping the write end
    beside the read end is what lets restoration close the pair, instead of
    leaking one descriptor per supervisor lifecycle until process exit.
    """

    read_fd: int
    write_fd: int


def install_signal_handlers(flags: dict[str, bool]) -> _WakeUpPipe:
    """Install termination handlers and return the wake-up pipe.

    The handlers only set *flags*. ``set_wakeup_fd`` writes the signal number to
    the pipe, so a signal wakes the supervisor's ``select``. ``SIGCHLD`` is
    included so a command exit wakes the wait promptly.

    A failure partway through installation closes whatever this call already
    created or relocated, so a supervisor that cannot install its handlers
    exits without leaving either end open.

    Parameters
    ----------
    flags : dict[str, bool]
        The mutable run state whose ``terminate`` flag the handlers set.

    Returns
    -------
    _WakeUpPipe
        Both ends of the wake-up pipe.
    """
    read_fd, write_fd = os.pipe()
    pipe = _WakeUpPipe(read_fd, write_fd)
    try:
        # A host that left one of its standard descriptors closed can make the
        # request memfd reuse that number; after it is closed the wake-up pipe
        # would otherwise reuse the same slot and be closed by
        # ``close_standard_streams``. Keep both ends above the standard streams.
        # Each relocation is recorded on ``pipe`` before the next can fail, so
        # the rollback below closes a relocated read end even when relocating
        # the write end raises.
        relocated_read = above_standard(read_fd)
        pipe = _WakeUpPipe(relocated_read, write_fd)
        relocated_write = above_standard(write_fd)
        pipe = _WakeUpPipe(relocated_read, relocated_write)
        os.set_blocking(pipe.write_fd, False)

        def _terminate(_number: int, _frame: object) -> None:
            """Record that a termination signal asked for cleanup."""
            flags["terminate"] = True

        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, _terminate)
        signal.signal(signal.SIGCHLD, lambda _number, _frame: None)
        signal.set_wakeup_fd(pipe.write_fd)
    except BaseException:
        _close_wake_up_pipe(pipe)
        raise
    return pipe


def restore_signal_handlers(pipe: _WakeUpPipe) -> None:
    """Restore default dispositions and close both ends of the wake-up pipe."""
    previous = signal.set_wakeup_fd(-1)
    for number in (
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGHUP,
        signal.SIGCHLD,
    ):
        signal.signal(number, signal.SIG_DFL)
    _close_wake_up_pipe(_WakeUpPipe(pipe.read_fd, pipe.write_fd))
    # Disabling the wake-up fd hands back the descriptor it was writing to
    # rather than closing it. It is this pipe's write end unless something else
    # redirected it, so close it when it is a third descriptor this call has not
    # already released.
    if previous >= 0 and previous not in {pipe.read_fd, pipe.write_fd}:
        with contextlib.suppress(OSError):
            os.close(previous)


def _close_wake_up_pipe(pipe: _WakeUpPipe) -> None:
    """Close both ends, tolerating an endpoint that was already released."""
    for fd in (pipe.read_fd, pipe.write_fd):
        if fd < 0:
            continue
        with contextlib.suppress(OSError):
            os.close(fd)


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
    "_WakeUpPipe",
    "close_standard_streams",
    "install_signal_handlers",
    "reclaim_after_failure",
    "restore_signal_handlers",
]
