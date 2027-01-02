"""Scripted real-child scenarios for owned live byte streams.

Each scenario is a complete exercise of one contract: causal exchange through
stdin and stdout, an EOF observed while another stream and the child remain
live, malformed and split UTF-8, large simultaneous output under a small
queue, a stalled consumer, cancellation while blocked, closing one reader, and
POSIX process-group containment when a descendant holds a pipe open.

Scenarios run in a separate interpreter under
:mod:`tests.helpers.supervised_scenario`, so a hang is killed with the whole
session rather than abandoned. They communicate success by exiting zero; a
raised ``RuntimeError`` carries the failing observation.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import typing as typ
from pathlib import Path

from cuprum import (
    ExecutionContext,
    StdinStream,
    StreamClosure,
    TimeoutExpired,
)
from tests.helpers.live_byte_blocking_scenarios import (
    cancel_context_while_output_blocked,
    cancel_waiter_while_stdin_blocked,
    repeated_cancellation_during_teardown,
    stalled_then_resumed,
    terminate_releases_a_blocked_trailer,
)
from tests.helpers.live_byte_descendant_scenarios import (
    descendant_inherit,
    descendant_own_group,
)
from tests.helpers.live_byte_drain_scenarios import (
    drain_both_consumers,
    drain_large_simultaneous,
    drain_omitted_consumers,
    drain_one_consumer,
    drain_stdout_first_child,
    drain_with_full_capture,
    sequential_reader_blocks,
)
from tests.helpers.live_byte_failure_scenarios import (
    live_failure_stops_held_child,
    stdin_failure_stops_held_child,
)
from tests.helpers.live_byte_support import HANDLE_DEADLINE_S as _HANDLE_DEADLINE_S
from tests.helpers.live_byte_support import PAYLOAD_SIZE as _PAYLOAD_SIZE
from tests.helpers.live_byte_support import PYTHON as _PYTHON
from tests.helpers.live_byte_support import read_all as _read_all
from tests.helpers.live_byte_support import read_until as _read_until
from tests.helpers.live_byte_support import require as _require

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PREFIX = b"prefix:"
_ARGV_LENGTH = 2


async def prefix_before_input() -> None:
    """Observe a stdout prefix, then release a stdin producer through a barrier."""
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Yield the token only after the prefix has been observed."""
        await released.wait()
        yield b"token\n"

    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'prefix:')\n"
        "sys.stdout.buffer.flush()\n"
        "line = sys.stdin.buffer.readline()\n"
        "sys.stdout.buffer.write(b'after:' + line)\n"
        "sys.stdout.buffer.flush()\n"
    )
    handle = await _PYTHON("-c", code).start_bytes(
        stdin=StdinStream(produce()),
        context=ExecutionContext(cancel_grace=0.2),
    )
    head, tail = await _read_until(handle.stdout, _PREFIX)
    _require(handle.result is None, "the child must still be live at the barrier")
    released.set()
    rest = bytearray(tail)
    async for chunk in handle.stdout:
        rest.extend(chunk.data)
    result = await handle.wait()
    live = head + bytes(rest)
    _require(live == b"prefix:after:token\n", f"live bytes were {live!r}")
    _require(result.stdout == live, "capture must equal the live bytes")
    _require(result.ok, f"the child exited {result.exit_code}")


def _mark(step: str) -> None:
    """Report a scenario step on stderr, which the supervisor captures."""
    print(f"step:{step}", file=sys.stderr, flush=True)


async def independent_eof() -> None:
    """Observe stdout EOF while stderr and the child remain live."""
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Yield the stderr token only after stdout's EOF is observed."""
        await released.wait()
        yield b"go\n"

    # Closing fd 1 explicitly, then pointing it at devnull, is what makes the
    # pipe's write end close while the child remains alive. Closing only the
    # Python stream is not enough: stdio streams are opened with closefd off.
    # The child records each step in a file so a platform that never reports
    # the pipe's end still shows how far the child got.
    steps = Path(tempfile.mkdtemp(prefix="cuprum-eof-steps-")) / "steps.txt"
    # On Windows the CRT keeps its own duplicate of each standard handle, so
    # closing fd 1 closes only that duplicate; the inherited pipe handle in the
    # Win32 standard-handle slot must be closed too, or the pipe never ends.
    code = (
        "import os, pathlib, sys\n"
        "steps = pathlib.Path(sys.argv[1])\n"
        "def mark(text):\n"
        "    with steps.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(text + '\\n')\n"
        "sys.stdout.buffer.write(b'out')\n"
        "sys.stdout.buffer.flush()\n"
        "mark('flushed')\n"
        "if os.name == 'nt':\n"
        "    import _winapi, msvcrt\n"
        "    original = _winapi.GetStdHandle(_winapi.STD_OUTPUT_HANDLE)\n"
        "    crt = msvcrt.get_osfhandle(1)\n"
        "    os.close(1)\n"
        "    if original not in (0, -1) and original != crt:\n"
        "        _winapi.CloseHandle(original)\n"
        "        mark('closed-original')\n"
        "else:\n"
        "    os.close(1)\n"
        "mark('closed-stdout')\n"
        "null = os.open(os.devnull, os.O_WRONLY)\n"
        "os.dup2(null, 1)\n"
        "mark('redirected')\n"
        "sys.stdin.buffer.readline()\n"
        "mark('read-stdin')\n"
        "sys.stderr.buffer.write(b'err')\n"
        "sys.stderr.buffer.flush()\n"
        "mark('wrote-stderr')\n"
    )
    async with await _PYTHON("-c", code, str(steps)).start_bytes(
        stdin=StdinStream(produce()),
    ) as handle:
        # Bound each observation below the supervisor's watchdog so a stall on
        # one platform reports which step it was, not just a killed process.
        _mark("reading-stdout")
        try:
            out = await asyncio.wait_for(_read_all(handle.stdout), timeout=10.0)
        except TimeoutError:
            child_steps = (
                steps.read_text(encoding="utf-8") if steps.exists() else "<none>"
            )
            message = (
                "stdout EOF did not arrive: "
                f"closure={handle.stdout.closure!r}, "
                f"at_eof={handle.stdout.at_eof}, "
                f"buffered={handle.stdout.buffered_bytes}, "
                f"result={handle.result!r}, child-steps={child_steps!r}"
            )
            raise RuntimeError(message) from None
        _mark("stdout-eof")
        _require(out == b"out", f"stdout was {out!r}")
        _require(handle.stdout.closure is StreamClosure.EOF, "stdout must reach EOF")
        _require(handle.stderr.closure is None, "stderr must remain live")
        _require(handle.result is None, "the child must still be running")
        _mark("releasing-stdin")
        released.set()
        err = await asyncio.wait_for(_read_all(handle.stderr), timeout=10.0)
        _mark("stderr-eof")
        result = await asyncio.wait_for(handle.wait(), timeout=10.0)
        _mark("settled")
    _require(err == b"err", f"stderr was {err!r}")
    _require(result.stderr == b"err", "capture must equal the live bytes")


async def malformed_split_utf8() -> None:
    """Reconstruct invalid UTF-8 and a multibyte character split across reads."""
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Release the tail only after the live reader observed the prefix."""
        await released.wait()
        yield b"go\n"

    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'\\xff\\xe2')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stdin.buffer.readline()\n"
        "sys.stdout.buffer.write(b'\\x82\\xac\\n')\n"
        "sys.stdout.buffer.flush()\n"
    )
    expected = b"\xff\xe2\x82\xac\n"
    async with await _PYTHON("-c", code).start_bytes(
        stdin=StdinStream(produce()),
    ) as handle:
        # The handshake is what makes the split deterministic: the child
        # cannot write the euro sign's tail until the reader has consumed the
        # byte that begins it.
        head, _leftover = await _read_until(handle.stdout, b"\xff\xe2")
        _require(head == b"\xff\xe2", f"the prefix was {head!r}")
        released.set()
        live = head + await _read_all(handle.stdout)
        result = await handle.wait()
    _require(live == expected, f"live bytes were {live!r}")
    _require(result.stdout == expected, f"captured bytes were {result.stdout!r}")


async def large_simultaneous() -> None:
    """Reconstruct both pipes written concurrently under a small byte bound."""
    code = (
        "import sys, threading\n"
        f"out = bytes(range(256)) * {_PAYLOAD_SIZE // 256}\n"
        f"err = bytes(reversed(range(256))) * {_PAYLOAD_SIZE // 256}\n"
        "def write(stream, data):\n"
        "    stream.write(data)\n"
        "    stream.flush()\n"
        "writer = threading.Thread\n"
        "writer(target=write, args=(sys.stdout.buffer, out)).start()\n"
        "writer(target=write, args=(sys.stderr.buffer, err)).start()\n"
    )
    expected_out = bytes(range(256)) * (_PAYLOAD_SIZE // 256)
    expected_err = bytes(reversed(range(256))) * (_PAYLOAD_SIZE // 256)
    async with await _PYTHON("-c", code).start_bytes(max_buffered_bytes=1024) as handle:
        out, err = await asyncio.gather(
            _read_all(handle.stdout),
            _read_all(handle.stderr),
        )
        result = await handle.wait()
    _require(
        out == expected_out,
        f"live stdout differed at {_first_difference(out, expected_out)}",
    )
    _require(
        err == expected_err,
        f"live stderr differed at {_first_difference(err, expected_err)}",
    )
    _require(
        result.stdout == expected_out, "capture must equal the expected stdout bytes"
    )
    _require(
        result.stderr == expected_err, "capture must equal the expected stderr bytes"
    )


def _first_difference(actual: bytes, expected: bytes) -> str:
    """Describe the first differing offset, without dumping either payload."""
    for index, (left, right) in enumerate(zip(actual, expected, strict=False)):
        if left != right:
            return f"offset {index}: {left:#04x} != {right:#04x}"
    return f"lengths {len(actual)} != {len(expected)}"


async def stalled_then_wait() -> None:
    """Settle a run whose consumer never reads, without losing the capture."""
    code = (
        "import sys\n"
        f"sys.stdout.buffer.write(b'x' * {_PAYLOAD_SIZE})\n"
        "sys.stdout.buffer.flush()\n"
    )
    handle = await _PYTHON("-c", code).start_bytes(max_buffered_bytes=1024)
    result = await handle.wait(timeout=_HANDLE_DEADLINE_S)
    _require(
        handle.stdout.closure is StreamClosure.TRUNCATED_BY_SETTLEMENT,
        (f"a stalled reader must report truncation, got {handle.stdout.closure!r}"),
    )
    _require(
        result.stdout is not None and len(result.stdout) == _PAYLOAD_SIZE,
        ("the capture must survive a stalled consumer"),
    )
    _require(result.ok, f"the child exited {result.exit_code}")


async def cancel_while_blocked() -> None:
    """Preserve partial output when a deadline fires with a blocked writer."""
    code = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'prefix')\n"
        "sys.stdout.buffer.flush()\n"
        f"sys.stdout.buffer.write(b'x' * {_PAYLOAD_SIZE})\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(30)\n"
    )
    handle = await _PYTHON("-c", code).start_bytes(max_buffered_bytes=1024)
    head, _tail = await asyncio.wait_for(
        _read_until(handle.stdout, b"prefix"),
        timeout=_HANDLE_DEADLINE_S,
    )
    _require(head == b"prefix", f"the prefix was {head!r}")
    try:
        await handle.wait(timeout=0.5)
    except TimeoutExpired as exc:
        partial = exc.output
        if not isinstance(partial, bytes):
            message = f"a byte run must report byte output, got {type(partial)!r}"
            raise TypeError(message) from None
        _require(partial.startswith(b"prefix"), f"partial output was {partial[:16]!r}")
    else:
        message = "the wait should have expired"
        raise RuntimeError(message)
    _require(handle.result is not None, "the stopped child must have a recorded result")
    _require(
        handle.stdout.closure
        in {StreamClosure.EOF, StreamClosure.TRUNCATED_BY_SETTLEMENT},
        f"the reader ended as {handle.stdout.closure!r}",
    )


async def close_one_stream() -> None:
    """Close stdout while stderr and the child continue to completion."""
    code = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'out')\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(0.5)\n"
        "sys.stderr.buffer.write(b'err')\n"
        "sys.stderr.buffer.flush()\n"
    )
    async with await _PYTHON("-c", code).start_bytes() as handle:
        await handle.stdout.aclose()
        err = await _read_all(handle.stderr)
        result = await handle.wait()
    _require(
        handle.stdout.closure is StreamClosure.READER_CLOSED,
        (f"the closed reader ended as {handle.stdout.closure!r}"),
    )
    _require(err == b"err", f"stderr was {err!r}")
    _require(result.ok, f"the child exited {result.exit_code}")


_SCENARIOS = {
    "prefix_before_input": prefix_before_input,
    "independent_eof": independent_eof,
    "malformed_split_utf8": malformed_split_utf8,
    "large_simultaneous": large_simultaneous,
    "stalled_then_wait": stalled_then_wait,
    "cancel_while_blocked": cancel_while_blocked,
    "close_one_stream": close_one_stream,
    "cancel_context_while_output_blocked": cancel_context_while_output_blocked,
    "cancel_waiter_while_stdin_blocked": cancel_waiter_while_stdin_blocked,
    "repeated_cancellation_during_teardown": repeated_cancellation_during_teardown,
    "stalled_then_resumed": stalled_then_resumed,
    "terminate_releases_a_blocked_trailer": terminate_releases_a_blocked_trailer,
    "live_failure_stops_held_child": live_failure_stops_held_child,
    "stdin_failure_stops_held_child": stdin_failure_stops_held_child,
    "descendant_own_group": descendant_own_group,
    "descendant_inherit": descendant_inherit,
    "drain_both_consumers": drain_both_consumers,
    "drain_large_simultaneous": drain_large_simultaneous,
    "drain_stdout_first_child": drain_stdout_first_child,
    "drain_one_consumer": drain_one_consumer,
    "drain_omitted_consumers": drain_omitted_consumers,
    "drain_with_full_capture": drain_with_full_capture,
    # The negative control is registered so the supervised test can assert it
    # is killed by the deadline; it raises if it ever completes.
    "sequential_reader_blocks": sequential_reader_blocks,
}


def _wait4_unavailable() -> bool:
    """Report the asyncio fallback route for this scenario run."""
    return False


def main(argv: list[str]) -> int:
    """Dispatch one scenario by name and report success on standard output."""
    if len(argv) != _ARGV_LENGTH or argv[1] not in _SCENARIOS:
        print(f"usage: {argv[0]} <{'|'.join(sorted(_SCENARIOS))}>", file=sys.stderr)
        return 2
    name = argv[1]
    if os.environ.get("CUPRUM_LIVE_SCENARIO_WAIT_ROUTE") == "fallback":
        from cuprum import _wait4_spawn

        # Assigned through the module mapping: a plain attribute assignment
        # is rejected by the type checker, and `setattr` is rewritten back to
        # one by the formatter.
        vars(_wait4_spawn)["wait4_resource_measurement_available"] = _wait4_unavailable
    asyncio.run(_SCENARIOS[name]())
    print(f"SCENARIO-OK:{name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
