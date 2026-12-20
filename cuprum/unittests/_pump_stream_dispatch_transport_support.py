"""Transport and writer doubles shared by pump-stream dispatch tests.

These doubles model the small parts of an asyncio transport and writer that
dispatch tests inspect: descriptor exposure, pause/resume call counting,
recorded writes, EOF, and close. Keeping them in a focused module leaves the
dispatch support module under the file-size cap while giving the descriptor
and blocking tests one place to find the shared transport shapes.
"""

from __future__ import annotations

import asyncio


class _TransportWithoutPause:
    """Transport shim exposing fileno() and pipe info for tests."""

    def __init__(self, fd: int) -> None:
        """Store the file descriptor backing this stub transport."""
        self._fd = fd

    def get_extra_info(self, name: str) -> object | None:
        """Return stub transport info for the requested key."""
        if name != "pipe":
            return None
        return self

    def fileno(self) -> int:
        """Return the file descriptor exposed by this stub transport."""
        return self._fd


class _ReaderWithoutPause:
    """Test reader object holding a transport without pause support."""

    def __init__(self, fd: int) -> None:
        """Attach a pause-free transport built from the given descriptor."""
        self.transport = _TransportWithoutPause(fd)

    async def read(self, size: int) -> bytes:
        """Report end of input, so a post-pump settle finishes at once."""
        del size
        return b""


class _WriterWithoutPause:
    """Test writer object holding a transport without pause support."""

    def __init__(self, fd: int) -> None:
        """Attach a pause-free transport built from the given descriptor."""
        self.transport = _TransportWithoutPause(fd)


class _FdTransport:
    """Transport double exposing a descriptor and pause/resume hooks."""

    def __init__(self, fd: int) -> None:
        """Store the descriptor and start with no pause or resume calls."""
        self._fd = fd
        self.pause_calls = 0
        self.resume_calls = 0

    def get_extra_info(self, name: str) -> object | None:
        """Return this transport as the pipe info for descriptor extraction."""
        return self if name == "pipe" else None

    def fileno(self) -> int:
        """Return the descriptor this transport exposes."""
        return self._fd

    def is_closing(self) -> bool:
        """Report that the transport is still open."""
        return False

    def pause_reading(self) -> None:
        """Record a reader pause."""
        self.pause_calls += 1

    def resume_reading(self) -> None:
        """Record a reader resume."""
        self.resume_calls += 1


class _RecordingWriter:
    """Writer double that records writes, EOF, and close."""

    def __init__(self, fd: int) -> None:
        """Attach a transport exposing ``fd`` and start with no output."""
        self.transport = _FdTransport(fd)
        self.written = bytearray()
        self.eof = False
        self.closed = False

    def write(self, data: bytes) -> None:
        """Record bytes written downstream."""
        self.written.extend(data)

    async def drain(self) -> None:
        """Yield once, modelling backpressure without blocking."""
        await asyncio.sleep(0)

    def write_eof(self) -> None:
        """Record that downstream EOF was signalled."""
        self.eof = True

    def close(self) -> None:
        """Record that the writer was closed."""
        self.closed = True

    async def wait_closed(self) -> None:
        """Complete immediately; the double owns no transport to wait for."""
