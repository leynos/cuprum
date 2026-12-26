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

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    import pytest

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stream_reconcile import _Reconcile
    from cuprum._subprocess_wait_types import _DrainPair

import cuprum._subprocess_stream_settlement as settlement_module
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import _posix_only
from tests.helpers.timeouts import wait_for_marker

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


def _install_release_tracker(
    monkeypatch: pytest.MonkeyPatch,
    seen: list[str],
) -> None:
    """Record that the abandonment release route is reached."""
    original_release = settlement_module._release_abandoned_run

    async def tracking_release(context: _CollectionContext) -> None:
        """Record that the route reached its release, then release."""
        seen.append("released")
        await original_release(context)

    monkeypatch.setattr(
        settlement_module,
        "_release_abandoned_run",
        tracking_release,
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
import os, sys, time
ready_path = sys.argv[1]
read_fd, write_fd = os.pipe()
watch_read, watch_write = os.pipe()
pid = os.fork()
if pid == 0:
    # The grandchild holds the read end and never drains it. It waits for the
    # parent's write end of the watch pipe to reach end-of-file.
    os.close(write_fd)
    os.close(watch_write)
    os.close(read_fd)
    with open(ready_path, "w", encoding="utf-8") as ready:
        ready.write("ready")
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


async def _spawn_held_stdin_child(ready_path: Path) -> asyncio.subprocess.Process:
    """Start the child whose stdin read end a grandchild holds."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _HELD_STDIN_CHILD,
        str(ready_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


def _outliving_reconcile(release: asyncio.Event) -> _Reconcile:
    """Return a settlement that absorbs cancellation until *release* is set.

    A double that settled on the caller's cancellation would leave the
    settlement done, and the route would correctly skip the abandonment
    release. This case is about that release, so the settlement has to survive
    the cancellation to reach it.

    Returns
    -------
    _Reconcile
        The settlement the case hands to `_reconcile_bounded`.
    """

    async def reconcile(*_args: object) -> _DrainPair:
        """Absorb cancellation until released, then settle with nothing.

        Returns
        -------
        _DrainPair
            The empty pair this double settles with, never reached by the
            route it is abandoned through.
        """
        while not release.is_set():
            try:
                # Waiting on *release* is what lets the case's own ``set()``
                # end this settlement; a private event would leave it parked
                # until some later cancellation happened to arrive.
                await release.wait()
            except asyncio.CancelledError:
                continue
        return typ.cast("_DrainPair", None)

    return reconcile


class _CloseEvents(typ.NamedTuple):
    """Coordinate the close readiness and producer release in one test."""

    closing: asyncio.Event
    release: asyncio.Event


async def _cancel_while_parked(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
    events: _CloseEvents,
    read_descriptor: cabc.Callable[[], bool],
) -> bool:
    """Cancel a bounded reconcile once its writer's close has begun.

    The synchronization is *closing*, which the writer sets after it has
    started a close that cannot flush — not the settlement double, which starts
    before the close and would let the case read a descriptor nobody had tried
    to release yet.

    Returns
    -------
    bool
        Whether the descriptor was still open once the cancellation returned,
        read with no intervening yield.
    """
    from cuprum._subprocess_stream_settlement import _reconcile_bounded

    reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
    try:
        await asyncio.wait_for(events.closing.wait(), 10.0)
        assert read_descriptor(), (
            "the descriptor must be open when the close begins, or the case is "
            "about a pipe that was never held"
        )
        reconciliation.cancel()
        done, _ = await asyncio.wait({reconciliation}, timeout=5.0)
        assert reconciliation in done, (
            "cancelled reconciliation must settle inside the cleanup allowance"
        )
        assert reconciliation.cancelled(), (
            "the reconciliation must retain caller cancellation"
        )
        return read_descriptor()
    finally:
        events.release.set()
        if not reconciliation.done():
            reconciliation.cancel()
        await asyncio.gather(reconciliation, return_exceptions=True)


async def _parked_writer(
    stdin: asyncio.StreamWriter,
    transport: object,
    closing: asyncio.Event,
) -> None:
    """Fill the pipe and start the close that cannot flush, then park.

    *closing* is set once the graceful close has been started and the
    descriptor is still open, which is the state the abandonment has to
    resolve. The case waits on it rather than on the reconciliation double, so
    the descriptor it later reads really is one a close left behind.
    """
    stdin.write(b"x" * (1 << 20))
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stdin.drain(), 0.5)
    stdin.close()
    await asyncio.sleep(0)
    assert _stdin_descriptor_is_open(transport), (
        "the descendant must hold the read end, so the close cannot flush"
    )
    closing.set()
    await asyncio.Event().wait()


async def _settle_writer(writer: asyncio.Task[None]) -> None:
    """Cancel *writer*, surfacing the assertion it failed with before parking.

    A normally cancelled writer raises ``CancelledError``, which stays silent;
    an ``AssertionError`` from the writer's own precondition is the root cause
    of the timeout this teardown follows, so it is re-raised rather than
    discarded by ``gather(return_exceptions=True)``.
    """
    writer.cancel()
    (writer_outcome,) = await asyncio.gather(writer, return_exceptions=True)
    if isinstance(writer_outcome, AssertionError):
        raise writer_outcome


def test_an_in_progress_stdin_close_releases_the_real_descriptor(
    tmp_path: Path,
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
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> tuple[bool, bool]:
        """Cancel a bounded reconcile and read the descriptor straight after.

        Returns
        -------
        tuple[bool, bool]
            Whether the descriptor was still open once the cancellation had
            propagated, and whether the abandonment release ran at all.
        """
        seen: list[str] = []
        release = asyncio.Event()
        _install_release_tracker(monkeypatch, seen)
        ready = tmp_path / "held-stdin.ready"
        process = await _spawn_held_stdin_child(ready)
        writer: asyncio.Task[None] | None = None
        try:
            await wait_for_marker(
                ready,
                deadline=asyncio.get_running_loop().time() + 5.0,
            )
            stdin = process.stdin
            assert stdin is not None, "the case needs a real stdin pipe"
            transport = stdin.transport
            closing = asyncio.Event()
            writer = asyncio.ensure_future(_parked_writer(stdin, transport, closing))
            ctx = _CollectionContext(
                process=process,
                execution=_supervised_execution(),
                tasks=_owned_tasks((None, None), stdin_task=writer),
                pid=None,
            )
            # The return value is read with no yield after it, so it really is
            # the state the route left behind rather than a later loop pass.
            still_open = await _cancel_while_parked(
                ctx,
                _outliving_reconcile(release),
                _CloseEvents(closing, release),
                lambda: _stdin_descriptor_is_open(transport),
            )
        finally:
            # SIGKILL the direct child and wait, so the pipe closes and the
            # grandchild's watch pipe reaches end-of-file; nothing here owns the
            # grandchild.
            release.set()
            process.kill()
            await process.wait()
            if writer is not None:
                await _settle_writer(writer)
        return still_open, bool(seen)

    still_open, released = asyncio.run(run_case())

    assert released, "the cancellation must reach the abandonment release"
    assert not still_open, (
        "the abandonment must close the real stdin descriptor before the "
        "cancellation returns"
    )
