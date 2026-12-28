"""Install and restore supervisor signal dispositions and wake-up pipes.

Only the standard library and supervisor descriptor adapter are imported so
this module remains usable by the isolated supervisor interpreter.
"""

from __future__ import annotations

import dataclasses as dc
import os
import signal

from cuprum._supervisor_fds import _close_descriptors, above_standard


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


def _open_wake_pipe() -> _WakeUpPipe:
    """Open both ends above standard streams, rolling back partial relocation."""
    raw_read, raw_write = os.pipe()
    # A host that left one of its standard descriptors closed can make the
    # request memfd reuse that number; after it is closed the wake-up pipe
    # would otherwise reuse the same slot and be closed by
    # ``close_standard_streams``. Keep both ends above the standard streams.
    # ``above_standard`` takes ownership of its argument in every outcome, so
    # each relocation is rolled back by closing only what it did not close.
    try:
        read_fd = above_standard(raw_read)
    except BaseException:
        os.close(raw_write)
        raise
    try:
        write_fd = above_standard(raw_write)
    except BaseException:
        os.close(read_fd)
        raise
    return _WakeUpPipe(read_fd, write_fd)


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
    pipe = _open_wake_pipe()
    try:
        os.set_blocking(pipe.write_fd, False)

        def _terminate(_number: int, _frame: object) -> None:
            """Record that a termination signal asked for cleanup."""
            flags["terminate"] = True

        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(number) != signal.SIG_IGN:
                signal.signal(number, _terminate)
        signal.signal(signal.SIGCHLD, lambda _number, _frame: None)
        signal.set_wakeup_fd(pipe.write_fd)
    except BaseException:
        _close_descriptors(pipe.read_fd, pipe.write_fd)
        raise
    return pipe


def restore_signal_handlers(pipe: _WakeUpPipe) -> tuple[OSError, ...]:
    """Restore dispositions and release the wake-up descriptors once.

    Returns
    -------
    tuple[OSError, ...]
        Unexpected close failures, without masking an active supervision
        exception. The dedicated supervisor exits immediately after reporting.
    """
    previous = signal.set_wakeup_fd(-1)
    for number in (
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGHUP,
        signal.SIGCHLD,
    ):
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, signal.SIG_DFL)
    descriptors = (pipe.read_fd, pipe.write_fd)
    if previous >= 0 and previous not in descriptors:
        return _close_descriptors(*descriptors, previous)
    return _close_descriptors(*descriptors)


__all__ = ["_WakeUpPipe", "install_signal_handlers", "restore_signal_handlers"]
