"""Abandonment contracts for the post-exit settlement.

A settlement abandoned at the cleanup window never reaches its own teardown,
which is the only other place a run's spill files and parent-side output pipes
are closed. These cases pin that the abandonment path releases both, using a
real file-backed capture and real pipes with a reader that never stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import os
import sys
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._subprocess_stream_deadline import _CollectionContext
from cuprum._subprocess_stream_run import _settle_group_and_reconcile_consumers
from cuprum._subprocess_stream_settlement import (
    _reclaim_expired_settlement,
    _reconcile_bounded,
    _release_abandoned_run,
)
from cuprum._subprocess_wait import _drain_context
from cuprum.capture_policy import FileBackedCapture
from cuprum.sh import ProcessGroupPolicy
from cuprum.unittests._startup_abandon_support import _execution
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
    _spawn_pipe_holder,
    _transport_is_closing,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


async def _park_until_released(release: asyncio.Event) -> None:
    """Wait for *release*, absorbing any cancellation along the way.

    A fresh event per turn would leave the task parked after the case sets
    ``release``: it wakes, finds the flag set on the next turn, and only then
    exits — or never, if it is parked on a cancellation it absorbed. Waiting on
    ``release`` itself makes the flag the wake condition.
    """
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue


def _park_a_reader_that_never_stops() -> tuple[
    asyncio.Task[_DrainPair], asyncio.Event, asyncio.Event
]:
    """Return a cancel-resistant reader, its cancel signal, and its release."""
    handling = asyncio.Event()
    release = asyncio.Event()

    async def never_stops() -> _DrainPair:
        """Absorb every cancellation until the case releases it."""
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                handling.set()
        msg = "the released reader owes no capture"
        raise AssertionError(msg)

    return asyncio.ensure_future(never_stops()), handling, release


async def _assert_abandonment_released(
    process: asyncio.subprocess.Process,
    directory: Path,
) -> None:
    """Require both output pipes closed and no spill file left behind."""
    assert _transport_is_closing(process.stdout), (
        "the abandoned run's stdout transport must be released"
    )
    assert _transport_is_closing(process.stderr), (
        "the abandoned run's stderr transport must be released"
    )
    assert not await asyncio.to_thread(os.listdir, directory), (
        "the abandoned run's capture spill must be removed"
    )


def test_an_abandoned_settlement_releases_captures_and_transports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that never stops cannot hold a spill file or an output pipe.

    The settlement is abandoned at the cleanup window, so its own teardown
    never runs. The spill file and the parent-side descriptors are closed by
    the abandonment path instead, and this case checks the real file and the
    real transports rather than a double.
    """
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> None:
        """Prime a real spill, then abandon a settlement on a parked reader."""
        process = await _spawn_pipe_holder()
        try:
            sink = build_accumulator(policy, stream="stdout", settings=settings)
            assert sink is not None, "the file-backed policy must build a sink"
            await sink.absorb(b"spilled")
            assert await asyncio.to_thread(os.listdir, tmp_path), (
                "the primed capture must create a spill"
            )
        except BaseException:
            process.kill()
            await process.wait()
            raise
        reader, handling, release = _park_a_reader_that_never_stops()
        tasks = _owned_tasks((reader, None), (sink, None))
        execution = _execution(policy)
        ctx = _CollectionContext(
            process=process,
            execution=execution,
            tasks=tasks,
            pid=None,
        )
        try:
            settlement = asyncio.ensure_future(
                _settle_group_and_reconcile_consumers(
                    process,
                    execution,
                    tasks,
                    _drain_context(execution, tasks, None, preserve=True),
                )
            )
            await handling.wait()
            result = await _reclaim_expired_settlement(ctx, settlement)
            assert result is None, (
                "a settlement that never finishes must report an expiry"
            )
            await _assert_abandonment_released(process, tmp_path)
        finally:
            release.set()
            await asyncio.wait({reader}, timeout=2.0)
            process.kill()
            await process.wait()

    asyncio.run(run_case())


def test_a_cancellation_during_release_still_propagates(
    tmp_path: Path,
) -> None:
    """A release that is cancelled must not swallow the caller's cancellation."""

    async def run_case() -> bool:
        """Cancel the release while its capture close is parked."""
        releasing = asyncio.Event()
        parked = asyncio.Event()

        class _SlowSink:
            """A capture accumulator whose cleanup finishes only when told."""

            async def cleanup(self) -> None:
                """Park until the test releases it."""
                releasing.set()
                await parked.wait()

            def close(self) -> None:
                """Accept the synchronous close this path never asks for."""

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast("_SubprocessExecution", typ.cast("object", None)),
            tasks=_owned_tasks((None, None), (typ.cast("object", _SlowSink()), None)),
            pid=None,
        )
        release = asyncio.ensure_future(_release_abandoned_run(ctx))
        await releasing.wait()
        release.cancel()
        await asyncio.sleep(0)
        # The capture close is shielded, so the caller's cancellation cannot
        # interrupt it: the release finishes the close first.
        assert not release.done(), (
            "the shielded capture close must complete before the cancellation lands"
        )
        parked.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(release, 5.0)
        return release.cancelled() or release.done()

    assert asyncio.run(run_case()), (
        "the cancellation must end the release rather than continue past it"
    )


def test_a_cancelled_production_reconcile_releases_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caller cancellation before the window expires releases the run.

    The reconciliation runs under a shield that waits for its inner task with
    no bound, and a reader that suppresses cancellation keeps that task in the
    consumer gather. The cancellation allowance bounds that wait, and the run
    is abandoned with its real spill removed and its real pipes released while
    the reader stays parked.
    """
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    def _reject_expiry(*_args: object, **_kwargs: object) -> None:
        """Fail the case if the expiry branch is what released the run."""
        msg = "the expiry branch ran; this case must exercise the cancellation one"
        raise AssertionError(msg)

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._reclaim_expired_settlement",
        _reject_expiry,
    )

    async def run_case() -> None:
        """Cancel the caller early and read what the run left behind."""
        process = await _spawn_pipe_holder()
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        reader, handling, release = _park_a_reader_that_never_stops()
        tasks = _owned_tasks((reader, None), (sink, None))
        # The allowance applies only to the supervised policy; without this the
        # reconciliation is correctly unbounded and the case would hang. The
        # bundle is frozen, so the policy is replaced rather than assigned.
        execution = dc.replace(
            _execution(policy),
            process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
        )
        ctx = _CollectionContext(
            process=process,
            execution=execution,
            tasks=tasks,
            pid=None,
        )
        try:
            reconciliation = asyncio.ensure_future(
                _reconcile_bounded(ctx, _settle_group_and_reconcile_consumers)
            )
            # Wait until the reader has actually absorbed a cancellation: that
            # proves the reconciliation is inside its shielded gather, which is
            # the state this case is about. A sleep would only usually get here.
            await asyncio.wait_for(handling.wait(), 5.0)
            reconciliation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reconciliation
            await _assert_abandonment_released(process, tmp_path)
        finally:
            release.set()
            await asyncio.wait({reader}, timeout=2.0)
            process.kill()
            await process.wait()

    asyncio.run(run_case())


def test_cancelling_during_the_close_still_removes_the_spill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation mid-close must not leave the spill file behind.

    A spill handle marks itself closed before it awaits the file close, so a
    cancellation landing inside that await would skip the unlink and leave a
    retry that is already a no-op. The close is gated at its first suspension
    point so the cancellation provably lands while it is in progress, rather
    than before it starts.
    """
    from cuprum._capture_types import SpillHandle

    entered = asyncio.Event()
    gate = asyncio.Event()
    real_close = SpillHandle.close

    async def gated_close(
        self: SpillHandle,
        *,
        remove: bool = True,
    ) -> None:
        """Signal that the close has begun, wait for the gate, then close."""
        entered.set()
        await gate.wait()
        await real_close(self, remove=remove)

    monkeypatch.setattr(SpillHandle, "close", gated_close)
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)

    async def run_case() -> list[str]:
        """Cancel the release mid-close and report what remains."""
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_execution(policy),
            tasks=_owned_tasks((None, None), (sink, None)),
            pid=None,
        )
        release = asyncio.ensure_future(_release_abandoned_run(ctx))
        await asyncio.wait_for(entered.wait(), 5.0)
        release.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(release, 5.0)
        return typ.cast("list[str]", await asyncio.to_thread(os.listdir, tmp_path))

    assert asyncio.run(run_case()) == [], (
        "a cancellation during the close must still remove the spill"
    )


def test_an_expiry_reclaims_a_parked_stdin_writer_before_it_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that absorbs cancellation cannot hold up the abandonment.

    `_reconcile_run_tasks` cancels the stdin writer before it drains, and the
    write end a parked producer holds is released by that cancellation. The
    reclaim is bounded, so a producer that swallows the cancellation cannot
    keep the run open; this pins the bound rather than the ordering alone.
    """
    from cuprum._subprocess_stdin_reclaim import _cancel_stdin_writer

    monkeypatch.setattr(
        "cuprum._subprocess_stdin_reclaim._STDIN_RECLAIM_BUDGET_S",
        0.05,
    )

    async def run_case() -> None:
        """Cancel a writer that never stops and require the reclaim to return."""
        handling = asyncio.Event()
        release = asyncio.Event()

        async def parked_producer() -> None:
            """Absorb every cancellation until the case releases it."""
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    handling.set()
            msg = "the released writer owes nothing"
            raise AssertionError(msg)

        writer = asyncio.ensure_future(parked_producer())
        await asyncio.sleep(0)
        reclaim = asyncio.ensure_future(_cancel_stdin_writer(writer, budget=0.05))
        try:
            await asyncio.wait_for(handling.wait(), 5.0)
            await asyncio.wait_for(reclaim, 5.0)
        finally:
            release.set()
            await asyncio.wait({writer}, timeout=2.0)

    asyncio.run(run_case())


def test_an_abandoned_run_closes_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A producer parked after cancellation cannot leave stdin open.

    The writer's own close lives in the frame that finishes the write, so a
    producer that suppresses cancellation inside ``__anext__`` never reaches
    it. The abandonment release closes stdin itself, and the close aborts the
    transport when the reader end never drains. The real pipe is checked while
    the producer is still parked.
    """
    from cuprum._subprocess_stream_settlement import _release_abandoned_run

    async def run_case() -> bool:
        """Park a producer in ``__anext__`` and read the stdin transport."""
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdin = process.stdin
        assert stdin is not None, "the case needs a real stdin pipe"
        release = asyncio.Event()
        ctx = _CollectionContext(
            process=process,
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(observation=None),
            ),
            tasks=_owned_tasks((None, None), (None, None)),
            pid=None,
        )
        try:
            await _release_abandoned_run(ctx)
            return stdin.is_closing()
        finally:
            release.set()
            process.kill()
            await process.wait()

    assert asyncio.run(run_case()), (
        "the abandonment must close the child's stdin transport"
    )


def _parked_writer_case() -> tuple[asyncio.Task[None], asyncio.Event, asyncio.Event]:
    """Return a writer parked inside its producer, plus its release and signal."""
    handling = asyncio.Event()
    release = asyncio.Event()

    async def parked_writer() -> None:
        """Park inside the producer, absorbing every cancellation."""
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                handling.set()

    return asyncio.ensure_future(parked_writer()), handling, release


def _supervised_execution() -> _SubprocessExecution:
    """Return a supervised bundle with no capture and no deadline.

    Returns
    -------
    _SubprocessExecution
        The bundle `_reconcile_bounded` reads for this case.
    """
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


def test_a_finished_reconcile_closes_a_parked_writers_stdin() -> None:
    """A writer parked past its reclaim budget cannot leave stdin open.

    `_cancel_stdin_writer` returns when its budget expires even though the
    writer is still inside the producer, so the writer's own close never runs.
    The reconciliation then finishes on its consumers alone. This drives
    `_reconcile_bounded` with settled consumers and a parked writer, and checks
    the real pipe before the producer is released.
    """
    from cuprum._subprocess_stream_settlement import _reconcile_bounded

    async def run_case() -> bool:
        """Settle the consumers, park the writer, and read stdin.

        Returns
        -------
        bool
            Whether the child's stdin transport was released.
        """
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdin = process.stdin
        assert stdin is not None, "the case needs a real stdin pipe"
        writer, _handling, release = _parked_writer_case()
        tasks = _owned_tasks((None, None))
        typ.cast("object", tasks).__dict__["stdin_task"] = writer
        ctx = _CollectionContext(
            process=process,
            execution=_supervised_execution(),
            tasks=tasks,
            pid=None,
        )

        async def settled_reconcile(*_args: object) -> _DrainPair:
            """Settle on the consumers alone, leaving the writer parked.

            Returns
            -------
            _DrainPair
                An empty pair, as a non-capturing drain would report.
            """
            await asyncio.sleep(0)
            return typ.cast("_DrainPair", (None, None))

        try:
            await _reconcile_bounded(ctx, settled_reconcile)
            return stdin.is_closing()
        finally:
            release.set()
            await asyncio.wait({writer}, timeout=2.0)
            process.kill()
            await process.wait()

    assert asyncio.run(run_case()), (
        "a finished reconciliation must still close a parked writer's stdin"
    )


def test_a_cancellation_during_the_stdin_close_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation that lands inside the stdin close still propagates.

    `_release_parked_stdin` runs after the drain, whose result the caller is
    owed — but a cancellation is a request that the task stop, so it must reach
    the caller rather than being replaced by that result.
    """
    from cuprum._subprocess_stream_settlement import _release_parked_stdin

    async def run_case() -> None:
        """Cancel the release while its stdin close is parked."""
        closing = asyncio.Event()
        parked = asyncio.Event()
        writer = asyncio.ensure_future(asyncio.Event().wait())

        async def slow_close(_ctx: _CollectionContext) -> None:
            """Park inside the close until the test releases it."""
            closing.set()
            await parked.wait()

        monkeypatch.setattr(
            "cuprum._subprocess_stream_settlement._close_child_stdin",
            slow_close,
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_supervised_execution(),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        typ.cast("object", ctx.tasks).__dict__["stdin_task"] = writer
        release = asyncio.ensure_future(_release_parked_stdin(ctx))
        await closing.wait()
        release.cancel()
        await asyncio.sleep(0)
        parked.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(release, 5.0)
        await asyncio.wait({writer}, timeout=1.0)

    asyncio.run(run_case())


#: A child whose stdin read end is held by a grandchild that never reads it.
#: The graceful close therefore cannot flush, and only an abort releases the
#: parent's descriptor — the state the abandonment path exists for.
#:
#: The grandchild's exit signal is a pipe held from the parent, not
#: `os.getppid()`. Once the parent dies the grandchild is reparented, so the
#: parent probe would then watch the *adoptive* parent and could outlive the
#: test; a pipe reaches end-of-file exactly when the parent's write end closes,
#: whoever the kernel reparents it to. The parent closes its end before its own
#: exit, so the grandchild always leaves.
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
        tasks = _owned_tasks((None, None))
        tasks.stdin_task = writer
        ctx = _CollectionContext(
            process=process,
            execution=_supervised_execution(),
            tasks=tasks,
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


def test_an_abandoned_runs_late_chunk_creates_no_spill_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation-resistant reader's later chunk creates no spill file.

    The reader returns from its callback after the run was abandoned and
    absorbs one more chunk. If that chunk crosses the spill threshold the file
    would have no owner and outlive the run, so the abandonment release and the
    chunk must not between them leave anything behind. This drives the
    production abandonment path rather than the accumulator alone.
    """
    policy = FileBackedCapture(spill_threshold_bytes=8, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> list[str]:
        """Abandon a parked reconcile, then hand the capture a late chunk.

        Returns
        -------
        list[str]
            The spill directory's contents afterwards.
        """
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"small")
        assert await asyncio.to_thread(os.listdir, tmp_path) == [], (
            "the capture must still be in memory when it is abandoned"
        )
        release = asyncio.Event()

        async def parked() -> _DrainPair:
            """Park until released, absorbing every cancellation."""
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
            msg = "the released reader owes no capture"
            raise AssertionError(msg)

        reader = asyncio.ensure_future(parked())
        tasks = _owned_tasks((reader, None), (sink, None))
        execution = _execution(policy)
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=execution,
            tasks=tasks,
            pid=None,
        )
        try:
            drains = await _reconcile_bounded(
                ctx,
                _settle_group_and_reconcile_consumers,
            )
            assert drains is None, "the parked reconcile must report an expiry"
            # The reader survives the abandonment and takes one more chunk,
            # exactly as a callback that ignored cancellation would.
            await sink.absorb(b"x" * 4096)
            return typ.cast("list[str]", await asyncio.to_thread(os.listdir, tmp_path))
        finally:
            release.set()
            await asyncio.wait({reader}, timeout=2.0)

    assert asyncio.run(run_case()) == [], (
        "a chunk absorbed after abandonment must not create a spill file"
    )
