"""Stdin-descriptor release on the supervised abandonment route.

A descendant that holds the read end of the child's stdin without draining it
means the graceful close cannot flush: the stream is marked closing while the
parent's descriptor stays open, and only the abandonment that follows a caller
cancellation forces the release. These cases read the transport's real pipe
rather than a double, because `is_closing()` is already true in the state they
are about and would prove nothing on its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._subprocess_stream_deadline import _CollectionContext
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


def _supervised_execution() -> _SubprocessExecution:
    """Return a supervised bundle with no capture and no deadline."""
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            observation=None,
            timeout=None,
            supervises_descendants=True,
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
        ),
    )


#: A child whose stdin read end is held by a grandchild that never reads it.
#: The graceful close therefore cannot flush, and only an abort releases the
#: parent's descriptor — the state the abandonment path exists for.
#:
#: The grandchild's exit signal is a pipe held from the parent, not
#: `os.getppid()`. Once the parent dies the grandchild is reparented, so the
#: parent probe would then watch the *adoptive* parent and could outlive the
#: test; a pipe reaches end-of-file exactly when the parent's write end closes,
#: whoever the kernel reparents it to. The parent keeps its end open and lets
#: the kernel close it at exit, so the grandchild always leaves.
_HELD_STDIN_CHILD = """
import os, time
read_fd, write_fd = os.pipe()
watch_read, watch_write = os.pipe()
pid = os.fork()
if pid == 0:
    # The grandchild holds the read end and never drains it. It waits for the
    # parent's write end of the watch pipe to reach end-of-file.
    os.close(write_fd)
    os.close(watch_write)
    while os.read(watch_read, 1):
        pass
    os._exit(0)
os.close(read_fd)
os.close(watch_read)
os.dup2(write_fd, 0)
os.close(write_fd)
# Keep ``watch_write`` open and let the kernel close it when this process
# dies; that is the grandchild's only exit signal.
time.sleep(60)
"""


def _stdin_descriptor_is_open(transport: object) -> bool:
    """Return whether the transport's pipe descriptor is still open."""
    pipe = getattr(transport, "_pipe", None)
    return pipe is not None and not pipe.closed


async def _spawn_held_stdin_child() -> asyncio.subprocess.Process:
    """Start the child whose stdin read end a grandchild holds."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _HELD_STDIN_CHILD,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def _parked_writer(
    stdin: asyncio.StreamWriter,
    transport: object,
) -> None:
    """Fill the pipe and start the close that cannot flush, then park."""
    stdin.write(b"x" * (1 << 20))
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stdin.drain(), 0.5)
    stdin.close()
    await asyncio.sleep(0)
    assert _stdin_descriptor_is_open(transport), (
        "the descendant must hold the read end, so the close cannot flush"
    )
    await asyncio.Event().wait()


def test_an_in_progress_stdin_close_releases_the_real_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller cancellation releases a real descriptor a close left open.

    A descendant that holds the read end without draining it means the graceful
    close cannot flush, so the stream is marked closing while the parent's
    descriptor stays open. The abandonment that follows a caller cancellation
    must force that release rather than skip the stream. `is_closing()` is
    already true here and proves nothing, so the case reads the transport's
    real pipe, and it drives `_reconcile_bounded` rather than calling the close
    helper directly — the helper under test is the route, not the method.
    """
    from cuprum._subprocess_stream_settlement import _reconcile_bounded

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> tuple[bool, bool]:
        """Cancel a bounded reconcile and read the descriptor straight after.

        Returns
        -------
        tuple[bool, bool]
            Whether the descriptor was open when the close began, and whether
            it was still open once the cancellation had propagated.
        """
        process = await _spawn_held_stdin_child()
        stdin = process.stdin
        assert stdin is not None, "the case needs a real stdin pipe"
        transport = stdin.transport
        writer = asyncio.ensure_future(_parked_writer(stdin, transport))
        ctx = _CollectionContext(
            process=process,
            execution=_supervised_execution(),
            tasks=_owned_tasks((None, None), stdin_task=writer),
            pid=None,
        )
        held = asyncio.Event()

        async def reconcile(*_args: object) -> _DrainPair:
            """Hold the settlement so the cancellation is what ends it."""
            held.set()
            await asyncio.Event().wait()
            msg = "the abandoned reconcile owes no drains"
            raise AssertionError(msg)

        try:
            reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
            await held.wait()
            # The close has begun but cannot flush; the descriptor is open now.
            opened = _stdin_descriptor_is_open(transport)
            reconciliation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reconciliation
            # Read immediately: no yield, so this is what the route left behind.
            return opened, _stdin_descriptor_is_open(transport)
        finally:
            # SIGKILL the direct child and wait, so the pipe closes and the
            # grandchild's watch pipe reaches end-of-file; nothing here owns the
            # grandchild.
            process.kill()
            await process.wait()
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)

    opened, still_open = asyncio.run(run_case())

    assert opened, "the descendant must hold the read end, so the close cannot flush"
    assert not still_open, (
        "the abandonment must close the real stdin descriptor before the "
        "cancellation returns"
    )
