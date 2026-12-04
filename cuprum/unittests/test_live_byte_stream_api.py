"""The public ``start_bytes()`` surface: refusals, stdin, and capture options."""

from __future__ import annotations

import asyncio
import sys

import pytest

from cuprum import (
    ExecutionContext,
    ForbiddenProgramError,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    ScopeConfig,
    StdinInput,
    StdioTarget,
    scoped,
    sh,
)
from cuprum.unittests._live_byte_stream_support import (
    _PYTHON,
    _read_all,
    _start_and_wait,
)


def test_start_bytes_rejects_a_line_observer_before_spawning() -> None:
    """A byte run cannot carry a caller-supplied line observer."""
    options = RunOutputOptions(on_line=lambda line: None)
    with pytest.raises(ValueError, match="on_line"):
        asyncio.run(_PYTHON("-c", "pass").start_bytes(output=options))


def test_start_bytes_rejects_a_redirected_stream() -> None:
    """A handle reads both streams through parent-side pipes."""
    options = RunOutputOptions(capture=False, stdout=StdioTarget.inherit())
    with pytest.raises(ValueError, match="stdout cannot be redirected"):
        asyncio.run(_PYTHON("-c", "pass").start_bytes(output=options))


def test_start_bytes_rejects_an_invalid_queue_bound() -> None:
    """The live queue bound is a strictly positive integer."""
    with pytest.raises(ValueError, match="positive"):
        asyncio.run(_PYTHON("-c", "pass").start_bytes(max_buffered_bytes=0))
    with pytest.raises(TypeError, match="integer"):
        asyncio.run(_PYTHON("-c", "pass").start_bytes(max_buffered_bytes=True))


def test_start_bytes_enforces_the_allowlist() -> None:
    """A program outside the active scope is refused before a child exists."""
    other = Program("definitely-not-catalogued")
    catalogue = ProgramCatalogue.from_programs(
        Program(sys.executable),
        other,
        name="live-allowed",
    )
    allowed = sh.make(Program(sys.executable), catalogue=catalogue)
    forbidden = sh.make(other, catalogue=catalogue)
    with scoped(ScopeConfig(allowlist=frozenset({Program(sys.executable)}))):
        with pytest.raises(ForbiddenProgramError):
            asyncio.run(forbidden("-c", "pass").start_bytes())
        result = asyncio.run(_start_and_wait(allowed))
    assert result.ok, "the allowed program must still run"


def test_start_bytes_accepts_a_complete_stdin_payload() -> None:
    """``StdinInput`` is accepted and encoded by the execution context."""

    async def scenario() -> None:
        """Write a text payload and reconstruct the echoed bytes."""
        code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        async with await _PYTHON("-c", code).start_bytes(
            stdin=StdinInput(text="héllo"),
            context=ExecutionContext(encoding="utf-8"),
        ) as handle:
            received = bytearray()
            async for chunk in handle.stdout:
                received.extend(chunk.data)
            result = await handle.wait()
        assert bytes(received) == "héllo".encode(), (
            f"stdin and stdout must round-trip, got {bytes(received)!r}"
        )
        assert result.stdout == bytes(received), "capture must equal the live bytes"

    asyncio.run(scenario())


def test_start_bytes_honours_a_capture_opt_out() -> None:
    """Live bytes still flow when the caller disables capture."""

    async def scenario() -> None:
        """Run with capture disabled and consume the live output."""
        code = "import sys; sys.stdout.buffer.write(b'live'); sys.stdout.buffer.flush()"
        options = RunOutputOptions(capture=False)
        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            received = bytearray()
            async for chunk in handle.stdout:
                received.extend(chunk.data)
            result = await handle.wait()
        assert bytes(received) == b"live", (
            f"live delivery must be unaffected by capture, got {bytes(received)!r}"
        )
        assert result.stdout is None, "an opted-out stdout must not be captured"
        assert result.stderr is None, "an opted-out stderr must not be captured"

    asyncio.run(scenario())


def test_start_bytes_honours_a_per_stream_capture_opt_out() -> None:
    """One stream can be uncaptured while the other is retained."""

    async def scenario() -> None:
        """Disable stdout capture only."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
        )
        options = RunOutputOptions(capture_stdout=False)
        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            out, err = await asyncio.gather(
                _read_all(handle.stdout),
                _read_all(handle.stderr),
            )
            result = await handle.wait()
        assert out == b"out", f"stdout live bytes were {out!r}"
        assert err == b"err", f"stderr live bytes were {err!r}"
        assert result.stdout is None, "the opted-out stdout must not be captured"
        assert result.stderr == b"err", "the captured stderr must be retained"

    asyncio.run(scenario())
