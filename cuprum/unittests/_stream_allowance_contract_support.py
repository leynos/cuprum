"""Shared doubles for stream allowance contract tests."""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

from cuprum import _subprocess_stream_direct as _stream_direct
from cuprum._stream_drain_finish import _CapturedDrain

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _CollectionContext, _DrainPair


async def _observe_reconciliation(
    reconciliation: asyncio.Future[_DrainPair],
) -> _DrainPair:
    """Return a reconciliation result after bounded non-cancelling observation."""
    done, _ = await asyncio.wait({reconciliation}, timeout=2.0)
    assert reconciliation in done, (
        "the reconciliation must finish inside its observation bound"
    )
    return reconciliation.result()


class _RetainedSettle:
    """Retain the settlement task the allowance helper starts.

    ``_reconcile_within_allowance`` starts a ``settle`` task and abandons it at
    the allowance. The task outlives the helper's frame, so a caller that
    awaits only the helper's own coroutine never sees that task's outcome: a
    double that raises after the release would leave its failure unretrieved,
    and the loop would report it rather than the case. This seam keeps a handle
    on the task so the case can assert it ended as intended.
    """

    def __init__(self) -> None:
        """Start with no retained task."""
        self.task: asyncio.Task[_DrainPair] | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace the module's ``_start_settle`` with a retaining wrapper."""
        real = _stream_direct._start_settle

        def retaining(
            ctx: _CollectionContext,
            reconcile: cabc.Callable[..., cabc.Awaitable[_DrainPair]],
            *,
            preserve: bool = False,
        ) -> asyncio.Task[_DrainPair]:
            """Start the real settlement and keep the task."""
            self.task = real(ctx, reconcile, preserve=preserve)
            return self.task

        monkeypatch.setattr(_stream_direct, "_start_settle", retaining)

    async def retrieve(self) -> BaseException | None:
        """Await the retained task and report its outcome, if it failed.

        Returns
        -------
        BaseException | None
            The settlement's own failure, or ``None`` when it never completed,
            was cancelled, or finished cleanly.
        """
        if self.task is None:
            return None
        await asyncio.wait({self.task}, timeout=2.0)
        if not self.task.done() or self.task.cancelled():
            return None
        return self.task.exception()


async def _parked_reconciliation(
    started: asyncio.Event,
    release: asyncio.Event,
    *_args: object,
) -> _DrainPair:
    """Park past cancellation until the case releases the reconciliation."""
    started.set()
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue
    msg = "the released reconciliation owes no drains"
    raise AssertionError(msg)


def _assert_abandonment_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Require exactly one abandonment warning carrying pid and allowance."""
    records = [
        record
        for record in caplog.records
        if record.name == "cuprum._subprocess_stream_direct"
    ]
    assert len(records) == 1, (
        f"an abandoned reconciliation must log exactly one warning; got {records!r}"
    )
    record = records[0]
    assert record.getMessage() == "reconciliation_abandoned_at_cleanup_allowance", (
        f"the warning must name the abandonment; got {record.getMessage()!r}"
    )
    assert getattr(record, "cuprum_pid", None) == 4242, (
        "the warning must carry the run pid"
    )
    assert getattr(record, "cuprum_cleanup_allowance_s", None) == pytest.approx(2.0), (
        "the warning must carry the cleanup allowance"
    )


def _bare_execution() -> _SubprocessExecution:
    """Return a supervised execution bundle with no capture configured.

    The allowance applies only to the supervised policy, so the case must say
    which policy it is exercising; an unsupervised bundle keeps the historical
    unbounded shield.

    Returns
    -------
    _SubprocessExecution
        The bundle, marked as a supervised run.
    """
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=None,
            timeout=None,
            supervises_descendants=True,
        ),
    )


def _legacy_execution() -> _SubprocessExecution:
    """Return an `INHERIT` bundle, the policy the allowance must not apply to.

    Returns
    -------
    _SubprocessExecution
        The bundle, marked as an unsupervised run.
    """
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=types.SimpleNamespace(
                started_pid=None,
                monotonic_clock=lambda: 5.0,
                emit=lambda _phase, _details: None,
            ),
            timeout=None,
            supervises_descendants=False,
        ),
    )


def _allowance() -> float:
    """Return the cleanup window the abandonment is bounded by."""
    from cuprum._subprocess_stream_settlement import (
        _INCOMPLETE_CLEANUP_DRAIN_S,
    )

    return _INCOMPLETE_CLEANUP_DRAIN_S


class _RecordingSink:
    """A capture accumulator that records its own cleanup."""

    def __init__(self) -> None:
        """Start unclosed."""
        self.closed = False

    async def cleanup(self) -> None:
        """Record that the abandonment closed this sink."""
        self.closed = True

    def close(self) -> None:
        """Accept the synchronous close this path never asks for."""


async def _settle_with_capture() -> _CapturedDrain:
    """Settle with the text this stream captured."""
    await asyncio.sleep(0)
    return _CapturedDrain(payload="settled-text")


def _never_stops_reader(
    release: asyncio.Event,
) -> cabc.Callable[[], cabc.Awaitable[None]]:
    """Return a consumer that absorbs cancellation until *release* is set."""

    async def read() -> None:
        """Absorb every cancellation until the case releases this reader."""
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    return read


class _ReleasingProcess:
    """A process double that records every transport release."""

    def __init__(self, released: list[bool]) -> None:
        """Record into *released* and start with no streams."""
        self.released = released
        self.idle = None
        self.stdout = None
        self.stderr = None
        self.returncode = 0
        self.cleanup_incomplete = False

    def close_output_transports(self) -> None:
        """Record the release."""
        self.released.append(True)


async def _settle_late_with_capture() -> _CapturedDrain:
    """Settle with captured text after the supervised allowance would expire."""
    await asyncio.sleep(0.2)
    return _CapturedDrain(payload="settled-text")
