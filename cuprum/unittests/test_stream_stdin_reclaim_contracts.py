"""Stdin writer reclamation and release contracts."""

from __future__ import annotations

import asyncio
import sys
import types
import typing as typ

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._subprocess_stream_settlement import (
    _reconcile_bounded,
    _release_abandoned_run,
)
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.unittests._stream_abandonment_support import (
    _parked_writer_case,
    _supervised_execution,
)
from cuprum.unittests._stream_contract_support import (
    _await_released,
    _owned_tasks,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only

_SETTLEMENT_LOGGER = "cuprum._subprocess_stream_settlement"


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
            await _await_released(
                writer,
                sentinel="owes nothing",
                label="writer",
            )

    asyncio.run(run_case())


def test_an_abandoned_run_closes_stdin() -> None:
    """The abandonment release closes the child's real stdin transport."""

    async def run_case() -> bool:
        """Release an abandoned run and report whether its stdin closed."""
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
            process.kill()
            await process.wait()

    assert asyncio.run(run_case()), (
        "the abandonment must close the child's stdin transport"
    )


def test_a_finished_reconcile_closes_a_parked_writers_stdin() -> None:
    """A writer parked past its reclaim budget cannot leave stdin open.

    `_cancel_stdin_writer` returns when its budget expires even though the
    writer is still inside the producer, so the writer's own close never runs.
    The reconciliation then finishes on its consumers alone. This drives
    `_reconcile_bounded` with settled consumers and a parked writer, and checks
    the real pipe before the producer is released.
    """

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
            await _await_released(writer, sentinel=None, label="writer")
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

        # The release lives in its own module now, so that is where the close
        # is resolved; patching the settlement module's re-export would leave
        # the real close in place.
        monkeypatch.setattr(
            "cuprum._subprocess_stream_release._close_child_stdin",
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
        try:
            await asyncio.wait_for(closing.wait(), 5.0)
            release.cancel()
            await asyncio.sleep(0)
            parked.set()
            done, _ = await asyncio.wait({release}, timeout=5.0)
            assert release in done, (
                "the cancelled stdin release must finish inside its cleanup allowance"
            )
            assert release.cancelled(), "the stdin release must propagate cancellation"
        finally:
            parked.set()
            if not release.done():
                release.cancel()
            await asyncio.gather(release, return_exceptions=True)
            writer.cancel()
            await _await_released(writer, sentinel=None, label="writer")

    asyncio.run(run_case())
