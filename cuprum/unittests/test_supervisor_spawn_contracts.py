"""Signal and host-side spawn-request contracts for the supervisor."""

from __future__ import annotations

import contextlib
import errno
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the probe needs an isolated interpreter and signal table.
import sys

import pytest

from cuprum import _supervisor_signals
from cuprum._supervisor_spawn_request import _spawn_request_payload
from cuprum.unittests._supervisor_review_support import (
    _posix_only,
    _spawn_config,
)

pytestmark = _posix_only


def test_restoring_the_handlers_closes_both_wake_up_endpoints() -> None:
    """The wake-up pipe is released in full, not left half open.

    ``signal.set_wakeup_fd(-1)`` disables wake-ups and returns the previous
    descriptor without closing it, so a restore that closed only the read end
    would leak the write end once per supervisor lifecycle. The lifecycle runs
    in a fresh isolated interpreter, so the pytest process's signal
    dispositions and wake-up descriptor are never changed.
    """
    probe = (
        "import os\n"
        "from cuprum import _supervisor_signals as signals_module\n"
        "flags = {'terminate': False}\n"
        "pipe = signals_module.install_signal_handlers(flags)\n"
        "try:\n"
        "    assert pipe.read_fd > 2, pipe.read_fd\n"
        "    assert pipe.write_fd > 2, pipe.write_fd\n"
        "    read_fd, write_fd = pipe.read_fd, pipe.write_fd\n"
        "finally:\n"
        "    signals_module.restore_signal_handlers(pipe)\n"
        "def opened(fd):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "    except OSError:\n"
        "        return False\n"
        "    return True\n"
        "assert not opened(read_fd), 'read endpoint left open'\n"
        "assert not opened(write_fd), 'write endpoint left open'\n"
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        "restoring the handlers must close both wake-up endpoints in an "
        f"isolated interpreter; stderr={result.stderr!r}"
    )


def test_failed_write_end_relocation_closes_the_relocated_read_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed write-end relocation must not leak the relocated read end."""
    seen: list[int] = []
    relocated: list[int] = []
    real_close = os.close
    closed: list[int] = []

    def recording_close(fd: int) -> None:
        """Record each close so a double close is visible."""
        closed.append(fd)
        real_close(fd)

    def relocate_then_fail(fd: int) -> int:
        """Relocate the read end, then refuse the write end."""
        seen.append(fd)
        if relocated:
            os.close(fd)
            raise OSError(errno.EMFILE, "too many open files")
        new_fd = os.dup(fd)
        os.close(fd)
        relocated.append(new_fd)
        return new_fd

    monkeypatch.setattr(os, "close", recording_close)
    monkeypatch.setattr(_supervisor_signals, "above_standard", relocate_then_fail)

    try:
        with pytest.raises(OSError, match="too many open files"):
            _supervisor_signals.install_signal_handlers({"terminate": False})
        assert relocated, "the read end must relocate before the write end fails"
        for fd in (seen[0], relocated[0], seen[1]):
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)
        for fd in (seen[0], relocated[0], seen[1]):
            assert closed.count(fd) == 1, (
                f"descriptor {fd} must be closed once, not {closed.count(fd)} "
                f"times; closes={closed!r}"
            )
    finally:
        for fd in (*seen, *relocated):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_an_oversized_spawn_request_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host refuses a request past the protocol's size limit."""
    monkeypatch.setattr(
        "cuprum._supervisor_spawn_request._MAX_SPAWN_REQUEST_BYTES",
        8,
    )

    with pytest.raises(ValueError, match="exceeds"):
        _spawn_request_payload(_spawn_config(), inherited_environment={})


def test_the_inherited_environment_counts_towards_the_payload_limit() -> None:
    """Resolving inheritance must not bypass the existing transport bound."""
    from cuprum._supervisor_protocol import _MAX_SPAWN_REQUEST_BYTES

    with pytest.raises(ValueError, match="spawn request exceeds"):
        _spawn_request_payload(
            _spawn_config(),
            inherited_environment={"LARGE": "x" * _MAX_SPAWN_REQUEST_BYTES},
        )
