"""A controllable parent stdin for the standalone-command default scenarios.

A scenario that must observe what a child reads from the *parent's* stdin needs
a parent stdin it can shape: a pipe whose writer it holds open, optionally
pre-loaded with known bytes, and releasable when a reader must reach
end-of-file. That is the opposite of what a test process usually has, so it is
kept here rather than in a test body, and the scenario module composes it.

The three lifecycle points matter and are deliberately explicit:
``_ParentStdinPipe`` installs the pipe on descriptor 0, ``release`` closes the
write end to deliver end-of-file, and the context manager restores the original
descriptor. A pipe left open is the whole point of the empty cases — it is what
a child must *not* block on — and a pipe released too early would hide that.
"""

from __future__ import annotations

import os
import threading
import time

__all__ = [
    "INHERITED_PAYLOAD",
    "ParentStdinPipe",
    "ReleaseSoon",
]

#: Bytes a parent pipe is pre-loaded with for the inheritance cases. The
#: content is distinctive so a partial or extra read is obvious.
INHERITED_PAYLOAD = b"parent-stdin-payload\n"

#: How long an inheritance scenario waits before releasing the write end.
_RELEASE_DELAY_S = 0.5


class ParentStdinPipe:
    """A pipe installed as this process's descriptor 0, writable by the test.

    ``preload`` writes bytes into the pipe before a command runs, which gives
    an inheriting child something to read. ``release`` closes the write end, so
    a child's read reaches end-of-file; until then the pipe stays open, and a
    child that inherited it cannot finish.

    The saved descriptor is restored on exit, so a scenario's own final report
    on standard output is unaffected; nothing here writes to descriptor 0.
    """

    def __init__(self, preload: bytes | None = None) -> None:
        """Record the bytes to pre-load, or ``None`` to leave the pipe empty."""
        self._preload = preload
        self._read_fd = -1
        self._write_fd = -1
        self._saved_fd = -1
        # ``release`` can be called twice concurrently: by the watchdog thread
        # and by the context manager's exit. The lock makes the double close
        # impossible rather than merely unlikely, so the second caller cannot
        # close a descriptor number the process has since reused.
        self._lock = threading.Lock()

    def __enter__(self) -> ParentStdinPipe:
        """Install the pipe on descriptor 0 and pre-load it."""
        self._read_fd, self._write_fd = os.pipe()
        self._saved_fd = os.dup(0)
        os.dup2(self._read_fd, 0)
        if self._preload is not None:
            os.write(self._write_fd, self._preload)
        return self

    def release(self) -> None:
        """Close the write end, delivering end-of-file to a reader."""
        with self._lock:
            if self._write_fd < 0:
                return
            os.close(self._write_fd)
            self._write_fd = -1

    def __exit__(self, *_exc: object) -> None:
        """Restore descriptor 0 and close whatever is still open."""
        os.dup2(self._saved_fd, 0)
        os.close(self._saved_fd)
        os.close(self._read_fd)
        self.release()


class ReleaseSoon:
    """Release a parent pipe's writer shortly after a child starts.

    The release cannot happen before the command starts, because the payload is
    read by the *child*. It also cannot happen after the command returns,
    because a correct inheritance would then never see end-of-file. So it runs
    from a short-lived watchdog thread, and the caller asserts on the bytes read
    rather than on the timing: the child reads the buffered payload first and
    then waits for the end, so any release after its start is correct.
    """

    def __init__(self, pipe: ParentStdinPipe) -> None:
        """Record the pipe the watchdog releases."""
        self._pipe = pipe
        self._timer: threading.Thread | None = None

    def __enter__(self) -> ReleaseSoon:
        """Start the watchdog."""
        self._timer = threading.Thread(target=self._release_later, daemon=True)
        self._timer.start()
        return self

    def _release_later(self) -> None:
        """Close the write end after the child has had time to start."""
        time.sleep(_RELEASE_DELAY_S)
        self._pipe.release()

    def __exit__(self, *_exc: object) -> None:
        """Join the watchdog."""
        if self._timer is not None:
            self._timer.join(timeout=1.0)
