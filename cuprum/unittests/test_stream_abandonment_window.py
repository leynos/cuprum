"""The cleanup window bound on a drain that cannot settle its readers.

Cancelling a reader is a request, not a guarantee: a reader that suppresses
cancellation — a callback waiting on an external release, say — would otherwise
hold the settling gather, and through it the caller, for ever. These cases pin
the two halves of the bound: the drain returns its caller's results within the
window, and the abandonment is reported rather than passing as a clean teardown.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

import cuprum._stream_drain_bound as bound
from cuprum._stream_drain import _settle_consumers
from cuprum._subprocess_wait_types import _DrainContext
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

    from cuprum._pipeline_types import _EventDetails, _StageObservation
    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum._subprocess_wait_types import _StreamConsumerTask

pytestmark = _posix_only

# Short enough that a case which must wait it out stays quick, and long enough
# that a reader parked on an event never finishes inside it by accident.
_WINDOW_S = 0.05
# Generous observation bound: with the production bound removed the case must
# fail promptly instead of waiting on a reader that never settles.
_OBSERVATION_S = 5.0


async def _park_ignoring_cancellation(release: asyncio.Event) -> _CapturedDrain:
    """Park until *release* is set, absorbing every cancellation request.

    The suppression is the point: this is the reader the cleanup window exists
    to bound, and one that honoured the request would never exercise it. The
    case releases it afterwards, so nothing is left parked once the assertion
    has been made.

    Returns
    -------
    _CapturedDrain
        Never returned while parked; the case releases the reader after the
        window has expired, and the typed ``None`` documents that no reader in
        this module produces a capture.
    """
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue
    return typ.cast("_CapturedDrain", None)


async def _parked_reader() -> tuple[asyncio.Task[_CapturedDrain], asyncio.Event]:
    """Start a reader that ignores cancellation and return it with its release.

    The yield is what makes the reader the subject of the case: a task
    cancelled before its first step never enters the coroutine at all, so the
    suppression this window exists to bound would never be exercised.

    Returns
    -------
    tuple[asyncio.Task, asyncio.Event]
        The parked reader and the event that releases it.
    """
    release = asyncio.Event()
    reader = asyncio.ensure_future(_park_ignoring_cancellation(release))
    await asyncio.sleep(0)
    return reader, release


async def _settle_within_observation(
    settle: cabc.Coroutine[
        typ.Any, typ.Any, list[_CapturedDrain | BaseException | None]
    ],
    readers: cabc.Sequence[asyncio.Task[_CapturedDrain]],
    releases: cabc.Sequence[asyncio.Event],
) -> list[_CapturedDrain | BaseException | None]:
    """Require *settle* to finish inside the observation bound and clean up.

    The settlement runs as its own task so expiry is observed with
    ``asyncio.wait`` rather than ``wait_for``, which would wait for a
    cancellation the bounded replacement may suppress. Readers are always
    released and every task's outcome retrieved in ``finally``.

    Returns
    -------
    list[_CapturedDrain | BaseException | None]
        The settlement task's returned outcomes.
    """
    task = asyncio.ensure_future(settle)
    try:
        done, _ = await asyncio.wait({task}, timeout=_OBSERVATION_S)
        assert task in done, (
            "the settlement must finish inside the observation bound; a "
            "cancellation-resistant reader must not hold it open"
        )
        return task.result()
    finally:
        for release in releases:
            release.set()
        for reader in readers:
            reader.cancel()
        _, pending = await asyncio.wait(
            {task, *readers},
            timeout=_OBSERVATION_S,
        )
        for unfinished in pending:
            unfinished.cancel()
        await asyncio.gather(task, *readers, return_exceptions=True)


def _context(events: list[tuple[str, _EventDetails]]) -> _DrainContext:
    """Build the supervised drain context an abandonment is reported against."""
    return _DrainContext(
        captures=(None, None),
        pid=4321,
        observation=typ.cast("_StageObservation", _ObservationDouble(events)),
        bounded_settle=True,
    )


@dc.dataclass
class _ObservationDouble:
    """Record both arguments delivered by the best-effort drain reporter."""

    events: list[tuple[str, _EventDetails]]

    def emit(self, phase: str, details: _EventDetails) -> None:
        """Retain the event for assertions outside the fail-open boundary."""
        self.events.append((phase, details))


def test_a_reader_that_ignores_cancellation_cannot_hold_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain returns inside its window, reporting the reader it abandoned."""
    monkeypatch.setattr(bound, "_READER_SETTLE_S", _WINDOW_S)
    reported: list[tuple[str, _EventDetails]] = []

    async def run_case() -> list[_CapturedDrain | BaseException | None]:
        """Settle a reader that will not stop, releasing it afterwards."""
        reader, release = await _parked_reader()
        return await _settle_within_observation(
            _settle_consumers(
                typ.cast("tuple[_StreamConsumerTask, ...]", (reader,)),
                context=_context(reported),
            ),
            (reader,),
            (release,),
        )

    settled = asyncio.run(run_case())

    assert [(phase, event.error_type) for phase, event in reported] == [
        ("teardown_error", "ConsumerAbandoned")
    ], f"expected one abandonment event, got {reported!r}"
    assert settled == [None], (
        "an abandoned reader must contribute its stream's empty slot rather "
        f"than its own result; got {settled!r}"
    )


def test_an_abandoned_reader_is_reported_on_the_drain_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator can see a teardown that had to give up on a reader."""
    monkeypatch.setattr(bound, "_READER_SETTLE_S", _WINDOW_S)
    reports: list[tuple[tuple[str, str], ...]] = []

    def record_failure(
        _observation: object,
        *,
        pid: int | None,
        failures: cabc.Sequence[tuple[str, str]],
    ) -> None:
        """Capture the failing streams the drain reports."""
        assert pid == 4321, f"the report must name the run's child; got {pid!r}"
        reports.append(tuple(failures))

    monkeypatch.setattr(bound, "_report_teardown_drain_failure", record_failure)

    async def run_case() -> None:
        """Settle a reader that will not stop, releasing it afterwards."""
        reader, release = await _parked_reader()
        await _settle_within_observation(
            _settle_consumers(
                typ.cast("tuple[_StreamConsumerTask, ...]", (reader,)),
                context=_context([]),
            ),
            (reader,),
            (release,),
        )

    asyncio.run(run_case())

    assert reports == [(("stdout", "ConsumerAbandoned"),)], (
        "the abandoned reader must be reported against its own stream, so a "
        f"teardown that gave up is visible; got {reports!r}"
    )


def test_a_settled_drain_reports_no_abandonment() -> None:
    """A reader that finishes inside the window is not reported as abandoned."""
    reports: list[tuple[str, _EventDetails]] = []

    async def run_case() -> list[_CapturedDrain | BaseException | None]:
        """Settle a reader that has already finished."""

        async def finished() -> None:
            """Complete immediately so the settle finds a finished reader."""
            await asyncio.sleep(0)

        reader = asyncio.ensure_future(finished())
        # Awaited to completion first: a reader still pending would be
        # cancelled by the settle, and this case is about one that already
        # finished inside the window.
        await reader
        return await _settle_consumers(
            typ.cast("tuple[_StreamConsumerTask, ...]", (reader,)),
            context=_context(reports),
        )

    assert asyncio.run(run_case()) == [None], (
        "a reader that finished contributes its own result"
    )
    assert not reports, f"a settled drain emitted unexpected events: {reports!r}"


def test_a_legacy_drain_waits_for_a_reader_that_ignores_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a supervised context abandons a reader; the legacy gather waits."""
    monkeypatch.setattr(bound, "_READER_SETTLE_S", _WINDOW_S)
    reports: list[tuple[str, _EventDetails]] = []

    async def run_case() -> list[_CapturedDrain | BaseException | None]:
        """Drive a legacy drain until its reader is released."""
        reader, release = await _parked_reader()
        legacy = dc.replace(_context(reports), bounded_settle=False)
        settle = asyncio.ensure_future(
            _settle_consumers(
                typ.cast("tuple[_StreamConsumerTask, ...]", (reader,)),
                context=legacy,
            )
        )
        try:
            await asyncio.sleep(_WINDOW_S * 3)
            assert not settle.done(), (
                "a legacy drain must keep waiting for the reader, not abandon it"
            )
            release.set()
            return await asyncio.wait_for(settle, 2.0)
        finally:
            release.set()
            await asyncio.gather(reader, return_exceptions=True)

    assert asyncio.run(run_case()) == [None], (
        "the released reader contributes its own result once it finishes"
    )
    assert not reports, "a legacy drain must not report an abandonment"


def test_pending_readers_are_reported_under_their_own_stream_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A multi-reader drain reports each pending reader by its own stream."""
    monkeypatch.setattr(bound, "_READER_SETTLE_S", _WINDOW_S)
    reports: list[tuple[tuple[str, str], ...]] = []

    def record_failure(
        _observation: object,
        *,
        pid: int | None,
        failures: cabc.Sequence[tuple[str, str]],
    ) -> None:
        """Capture the reported failures after checking the run's pid."""
        assert pid == 4321, f"the report must name the run's child; got {pid!r}"
        reports.append(tuple(failures))

    monkeypatch.setattr(bound, "_report_teardown_drain_failure", record_failure)
    stream_names = ("stderr", "stderr", "stdout")

    async def run_case() -> None:
        """Settle three parked readers with named streams."""
        readers = []
        releases = []
        for _ in range(3):
            reader, release = await _parked_reader()
            readers.append(reader)
            releases.append(release)
        await _settle_within_observation(
            _settle_consumers(
                tuple(readers),
                stream_names=stream_names,
                context=_context([]),
            ),
            tuple(readers),
            tuple(releases),
        )

    asyncio.run(run_case())

    assert reports == [
        (
            ("stderr", "ConsumerAbandoned"),
            ("stderr", "ConsumerAbandoned"),
            ("stdout", "ConsumerAbandoned"),
        )
    ], (
        "each pending reader must be reported against its own stream, and a "
        f"third reader must not index past the two-stream table; got {reports!r}"
    )
