"""Opening remains owned by the admitted worker after its caller leaves."""

from __future__ import annotations

import asyncio
import io
import threading
import typing as typ

import pytest

from cuprum import ScopeConfig, TimeoutExpired, scoped, sh
from cuprum._bounded_delivery import BoundedDelivery, _DeliveryWorker
from cuprum._delivery_startup import _DeliveryStartup
from cuprum._line_stream import spawn as line_spawn
from cuprum._process_handle import tasks as handle_tasks
from cuprum.events import TerminalOutcome

if typ.TYPE_CHECKING:
    from cuprum.sh import Pipeline, RunOutputOptions, SafeCmd


def _verify_retirement(release: threading.Event, worker: _DeliveryWorker) -> None:
    """Prove the failed claim signalled abandonment before fallback cleanup."""
    release.set()
    thread = worker.require_thread()
    thread.join(2)
    assert not thread.is_alive(), "the failed claim must retire its own late result"


def test_late_open_is_finalized_on_original_worker() -> None:
    """Expiry cannot transfer a late session to a subsequent run."""
    entered, release = threading.Event(), threading.Event()
    operations: list[tuple[str, int]] = []

    def opening() -> str:
        """Hold session creation until the awaiter has abandoned it."""
        operations.append(("open", threading.get_ident()))
        entered.set()
        release.wait(5)
        return "owned"

    def finalize(session: str) -> None:
        """Observe retirement of the exact result from the late opening."""
        operations.append((session, threading.get_ident()))

    startup = _DeliveryStartup(opening, finalize)
    worker = _DeliveryWorker({}, 16, startup=startup.run)
    worker.start()
    try:
        assert entered.wait(2), "the worker must enter opening"
        with pytest.raises(TimeoutError):
            asyncio.run(startup.claim_result(0.0))
        assert operations == [("open", worker.require_thread().ident)], (
            "close waits for opening"
        )
        _verify_retirement(release, worker)
    finally:
        startup.abandon()
        release.set()
        worker.require_thread().join(2)
    assert operations == [
        ("open", worker.require_thread().ident),
        ("owned", worker.require_thread().ident),
    ], "one admitted worker must own both operations"


def test_open_failure_propagates_before_delivery() -> None:
    """An opening error must reach its caller without creating a drain."""

    def fail() -> str:
        """Simulate adapter initialization failing before ownership transfer."""
        raise ValueError("opening")

    startup = _DeliveryStartup(fail, lambda _session: None)
    worker = _DeliveryWorker({}, 16, startup=startup.run)
    worker.start()
    try:
        with pytest.raises(ValueError, match="opening"):
            asyncio.run(startup.claim_result(2))
    finally:
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), (
        "failed setup must release its worker"
    )


def test_cancelled_open_retires_on_worker() -> None:
    """Cancelling initialization keeps the slot charged through late close."""
    entered, release = threading.Event(), threading.Event()
    finalized: list[int] = []

    def opening() -> str:
        """Block until cancellation has detached the awaiter."""
        entered.set()
        release.wait(5)
        return "owned"

    startup = _DeliveryStartup(
        opening, lambda _session: finalized.append(threading.get_ident())
    )
    worker = _DeliveryWorker({}, 16, startup=startup.run)
    worker.start()

    async def cancel_open() -> None:
        """Cancel an active initialization without cancelling its worker."""
        task = asyncio.create_task(startup.claim_result(None))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        assert entered.wait(2), "the worker must be inside opening"
        asyncio.run(cancel_open())
        assert not finalized, "a session cannot close before opening returns"
        _verify_retirement(release, worker)
    finally:
        startup.abandon()
        release.set()
        worker.require_thread().join(2)
    assert finalized == [worker.require_thread().ident], (
        "late close belongs to the opening worker"
    )


def test_claimed_open_can_deliver_and_does_not_retire_early() -> None:
    """A claimed session stays with its run until explicit settlement."""
    finalized: list[str] = []
    startup = _DeliveryStartup(lambda: "owned", finalized.append)
    worker = _DeliveryWorker({}, 16, startup=startup.run)
    worker.start()
    try:
        assert asyncio.run(startup.claim_result(2)) == "owned", (
            "claim must return this opening"
        )
        startup.abandon()
    finally:
        worker.close(0.5)
        worker.require_thread().join(2)
    assert not finalized, "cancellation after transfer cannot revoke the run's session"
    assert not worker.require_thread().is_alive(), (
        "normal close must stop the admitted worker"
    )


@pytest.mark.parametrize(
    "kind",
    [
        "command",
        "pipeline",
        "command-bytes",
        "pipeline-bytes",
        "handle",
        "byte-handle",
        "lines",
    ],
)
def test_public_open_expiry_returns_without_spawning(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The synchronous public call returns while its initialization stays blocked."""
    from concurrent.futures import Future

    from cuprum.sh import BoundedDelivery, RunOutputOptions
    from cuprum.unittests._sink_test_support import RecordingSession
    from tests.helpers.catalogue import python_catalogue

    catalogue, program = python_catalogue()
    subject = sh.make(program, catalogue=catalogue)(
        "-c", "raise RuntimeError('child must not spawn')"
    )
    if kind.startswith("pipeline"):
        subject |= subject
    entered, release = threading.Event(), threading.Event()
    session = RecordingSession()
    completed: Future[BaseException | None] = Future()

    class BlockingOpening:
        """Keep the opening on hold beyond the public deadline."""

        def open_session(self, start: object) -> RecordingSession:
            """Expose entry and retain ownership until the test releases it."""
            entered.set()
            release.wait(5)
            return session

    def run() -> None:
        """Exercise loop shutdown as well as asynchronous timeout handling."""
        error = None
        try:
            with scoped(ScopeConfig(allowlist=frozenset([program]))):
                _exercise_opening_entry(
                    kind,
                    subject,
                    RunOutputOptions(
                        sink=BlockingOpening(),
                        delivery=BoundedDelivery(max_queued_bytes=128),
                    ),
                )
        except BaseException as failure:  # ruff: ignore[blind-except] - report the caller thread outcome.
            error = failure
        completed.set_result(error)

    spawn_attempted = threading.Event()

    def refuse_spawn(*_args: object, **_kwargs: object) -> typ.Never:
        """Fail if orchestration crosses the child-creation boundary."""
        spawn_attempted.set()
        msg = "a child was spawned after opening expiry"
        raise AssertionError(msg)

    monkeypatch.setattr("cuprum._subprocess_spawn._spawn_subprocess", refuse_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse_spawn)
    monkeypatch.setattr(line_spawn, "_spawn_subprocess", refuse_spawn)
    monkeypatch.setattr(handle_tasks, "_spawn_subprocess", refuse_spawn)
    caller = threading.Thread(target=run, daemon=True)
    caller.start()
    try:
        assert entered.wait(2), "initialization must begin before expiry"
        error = completed.result(2)
        assert isinstance(error, (TimeoutError, TimeoutExpired)), (
            "opening expiry must prevent execution"
        )
        assert session.closed == 0, "opening must settle before finalization"
    finally:
        release.set()
        caller.join(2)
    assert session.closed_event.wait(2), "late opening must eventually finalize"
    assert session.closed == 1, "late opening must finalize once"
    assert not spawn_attempted.is_set(), "late completion cannot authorize spawn"


def test_session_property_failure_is_closed_by_opening_worker() -> None:
    """A session whose routing accessor raises still has an accountable owner."""
    from cuprum._bounded_opening import _prepare_presentation
    from cuprum._delivery_factory import _attach_delivery_worker
    from cuprum._sink_lifecycle import _SinkBracket
    from cuprum.sinks import SessionOutcome, SessionStart
    from cuprum.unittests._sink_test_support import RecordingSession

    closed_on: list[int] = []

    class Session(RecordingSession):
        """Fail while resolving the newly opened destination."""

        @property
        def log(self) -> typ.Never:
            """Expose routing failure during initialization."""
            raise ValueError("routing")

        def close(self, outcome: SessionOutcome) -> None:
            """Record the worker that remains responsible for partial setup."""
            closed_on.append(threading.get_ident())
            super().close(outcome)

    class Sink:
        """Return a session whose opening succeeded but routing cannot."""

        def open_session(self, start: object) -> Session:
            """Transfer the partial session to the opening protocol."""
            return Session()

    bracket = _SinkBracket.open(
        Sink(),
        SessionStart(label="routing", argv=()),
        stderr=io.StringIO(),
        delivery=BoundedDelivery(128),
    )
    destination = io.StringIO()
    worker = _attach_delivery_worker(
        BoundedDelivery(128), (destination, destination), bracket=bracket
    )
    try:
        with pytest.raises(ValueError, match="routing"):
            asyncio.run(_prepare_presentation(bracket, None, 0.0, lambda: 0.0))
    finally:
        bracket.close_bounded(SessionOutcome(TerminalOutcome.CANCELLED), grace=0.0)
        worker.close(0)
        if worker.has_worker:
            worker.require_thread().join(2)
    assert closed_on == [worker.require_thread().ident], (
        "routing failure must close on its opening worker"
    )
    assert not worker.require_thread().is_alive(), (
        "partial initialization must release worker capacity"
    )


def _exercise_opening_entry(
    kind: str, subject: SafeCmd | Pipeline, output: RunOutputOptions
) -> None:
    """Exercise the complete public caller for each ownership contract."""
    if kind in {"command", "pipeline"}:
        subject.run_sync(timeout=0.05, output=output)
    elif kind.endswith("-bytes"):
        subject.run_bytes_sync(timeout=0.05, output=output)
    else:
        asyncio.run(
            _exercise_async_opening_entry(kind, typ.cast("SafeCmd", subject), output)
        )


async def _exercise_async_opening_entry(
    kind: str, subject: SafeCmd, output: RunOutputOptions
) -> None:
    """Pull lazy streams and await handle creation before their opening expires."""
    if kind == "lines":
        async with subject.lines(timeout=0.05, output=output) as stream:
            async for _line in stream:
                pass
    elif kind == "handle":
        await subject.start(timeout=0.05, output=output)
    else:
        await subject.start_bytes(timeout=0.05, output=output)


def test_late_retirement_failure_is_categorical(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The original worker reports a failed retirement without exception text."""

    def fail(_session: object) -> None:
        """Simulate a close error containing private destination details."""
        msg = "sensitive destination"
        raise RuntimeError(msg)

    startup = _DeliveryStartup(object, fail)
    startup.abandon()
    worker = _DeliveryWorker({}, 1, startup=startup.run)
    worker.start()
    worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), "retirement must release its permit"
    records = [record for record in caplog.records if record.name == "cuprum.delivery"]
    assert [record.getMessage() for record in records] == [
        "late_session_retirement_failed"
    ], "the sole warning must contain only the retirement category"
    assert "sensitive destination" not in caplog.text, "never log destination metadata"
