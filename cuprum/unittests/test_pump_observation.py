"""Registration and failure policy for the Rust-pump observation channel.

The failure policy here is a deliberate divergence from the exec-event channel,
which re-raises so a broken observe hook fails the command it was observing.
Every pump emission site sits on a path whose contract is that it must complete
— the Python-pump fall-back, hand-off setup, and cancellation unwinding — so a
raising collector must not be able to turn a pipeline that would have succeeded
into one that fails. These tests pin that divergence in both directions: the
failure is reported, and it does not travel. Shutdown signals are the exception
and always propagate.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import typing as typ

import pytest

from cuprum import _pipeline_streams
from cuprum.pump_events import (
    PumpEvent,
    RustPumpDeclineReason,
    RustPumpHandoffOutcome,
)
from cuprum.pump_observation import (
    _emit_pump_event,
    _emit_rust_pump_handoff_outcome,
    current_pump_hooks,
    observe_pump,
)
from cuprum.unittests._rust_pump_decline_test_helpers import decline_on_pause_failure
from cuprum.unittests._rust_pump_path_test_helpers import (
    force_pause_outcome,
    run_raw_fd_pump,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.pump_events import PumpHook

_LOGGER_NAME = "cuprum.pump_observation"
_DECLINE = PumpEvent(
    phase="declined",
    reason=RustPumpDeclineReason.RAW_FD_UNAVAILABLE,
)


class _BoomError(RuntimeError):
    """Stand-in for a metrics backend that fails while recording."""


def _raise_boom(_event: PumpEvent) -> None:
    """Fail the way a broken collector would."""
    raise _BoomError


def _observer_failure_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    """Return every recorded pump-observer failure."""
    return [
        record
        for record in caplog.records
        if record.__dict__.get("cuprum_action") == "pump_observer_failed"
    ]


def test_registration_is_scoped_to_its_block() -> None:
    """Hooks are visible inside the registration and gone after it."""
    seen: list[PumpEvent] = []

    assert current_pump_hooks() == (), "the channel must start empty"
    with observe_pump(seen.append):
        assert current_pump_hooks() == (seen.append,), (
            f"the hook must be registered inside its block, found "
            f"{current_pump_hooks()}"
        )
        _emit_pump_event(_DECLINE)
    assert current_pump_hooks() == (), "detaching must restore the prior hooks"

    _emit_pump_event(_DECLINE)
    assert len(seen) == 1, (
        f"only the event emitted inside the block may be delivered, got {seen}"
    )


def test_hooks_receive_events_in_registration_order() -> None:
    """Nested registrations deliver oldest-first, like the exec channel."""
    order: list[str] = []

    with (
        observe_pump(lambda _event: order.append("first")),
        observe_pump(lambda _event: order.append("second")),
    ):
        _emit_pump_event(_DECLINE)

    assert order == ["first", "second"], f"unexpected delivery order {order}"


def test_a_failing_hook_is_reported_and_the_rest_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One broken observer neither silences itself nor hides the next one."""
    seen: list[PumpEvent] = []

    with (
        caplog.at_level(logging.WARNING, logger=_LOGGER_NAME),
        observe_pump(_raise_boom),
        observe_pump(seen.append),
    ):
        _emit_pump_event(_DECLINE)

    records = _observer_failure_records(caplog)
    assert len(records) == 1, (
        f"a hook failure must be reported exactly once, found {len(records)}"
    )
    assert records[0].levelno == logging.WARNING, (
        "swallowing a hook failure quietly is what the policy forbids; it must "
        f"be a warning, found {records[0].levelname}"
    )
    assert records[0].exc_info is not None, (
        "the report must attach the traceback, or it names a failure without "
        "saying where it happened"
    )
    assert seen == [_DECLINE], (
        f"the surviving hook must still receive the event, got {seen}"
    )


def test_a_raising_collector_does_not_abort_the_fall_back(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken observer cannot break the hop it is observing.

    This is the requirement the divergence exists to satisfy. The decline site
    sits inside live stream pumping, and the hop it is about to fall back to
    would have succeeded; propagating here would abort a pipe hop because
    somebody's metrics backend was misconfigured.
    """
    with (
        caplog.at_level(logging.WARNING, logger=_LOGGER_NAME),
        observe_pump(_raise_boom),
    ):
        # No `pytest.raises`: reaching the assertion below *is* the assertion.
        decline_on_pause_failure(monkeypatch)

    assert _observer_failure_records(caplog), (
        "the collector's failure must still be reported, not discarded"
    )


def test_a_raising_collector_leaves_the_fall_back_signal_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hop still reports that it fell back, so the Python pump runs."""
    force_pause_outcome(
        monkeypatch,
        decline_reason=RustPumpDeclineReason.READER_PAUSE_FAILED,
    )
    with observe_pump(_raise_boom):
        handled = run_raw_fd_pump()

    assert handled is _pipeline_streams._RustHopResult.DECLINED, (
        "a decline must still report the Python-fallback signal, or the hop "
        "silently transfers nothing"
    )


def test_a_shutdown_signal_from_a_hook_still_travels() -> None:
    """``SystemExit`` is not caught; a shutdown request must not be absorbed."""

    def exit_now(_event: PumpEvent) -> None:
        """Raise the way an interpreter shutdown would."""
        raise SystemExit(3)

    with observe_pump(exit_now), pytest.raises(SystemExit):
        _emit_pump_event(_DECLINE)


def test_a_cancellation_from_a_hook_still_travels() -> None:
    """``CancelledError`` propagates rather than being logged and dropped."""

    def cancel_now(_event: PumpEvent) -> None:
        """Raise the way a cancelled task would."""
        raise asyncio.CancelledError

    with observe_pump(cancel_now), pytest.raises(asyncio.CancelledError):
        _emit_pump_event(_DECLINE)


def test_a_shutdown_signal_does_not_deny_later_hooks_the_event() -> None:
    """Every registered hook observes the event before the signal travels."""
    seen: list[PumpEvent] = []

    def raise_signal(_event: PumpEvent) -> None:
        """Raise the shutdown signal the emitter must still deliver."""
        raise KeyboardInterrupt

    with (
        observe_pump(raise_signal),
        observe_pump(seen.append),
        pytest.raises(KeyboardInterrupt),
    ):
        _emit_pump_event(_DECLINE)

    assert seen == [_DECLINE], (
        "a signal raised by one hook must not skip the hooks registered after it"
    )


@pytest.mark.parametrize(
    "signal",
    [SystemExit(3), KeyboardInterrupt(), asyncio.CancelledError()],
    ids=["system-exit", "keyboard-interrupt", "cancelled"],
)
def test_a_shutdown_signal_from_a_handoff_hook_still_travels(
    signal: BaseException,
) -> None:
    """Hand-off emission honours the same shutdown contract as declines."""

    def raise_signal(_event: PumpEvent) -> None:
        """Raise the shutdown signal while observing a hand-off."""
        raise signal

    with observe_pump(raise_signal), pytest.raises(type(signal)):
        _emit_rust_pump_handoff_outcome(RustPumpHandoffOutcome.SUBMITTED)


def test_an_awaitable_returning_hook_is_reported_and_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A coroutine-returning hook is reported, and its coroutine is closed.

    Pump hooks are synchronous by contract. An unclosed coroutine would
    resurface later as an unrelated ``never awaited`` warning attached to no
    useful context. That warning is emitted when the coroutine is *finalized*,
    which CPython reference counting happens to do promptly here — so watching
    for it would pin the interpreter's collection timing rather than the
    property. The coroutine's own state answers the question directly.
    """
    created: list[cabc.Coroutine[object, object, None]] = []

    async def async_hook_body() -> None:
        """Do nothing; only its coroutine object matters here."""

    def async_hook(_event: PumpEvent) -> None:
        """Return a coroutine, which the contract does not allow."""
        coro = async_hook_body()
        created.append(coro)
        return typ.cast("None", coro)

    with (
        caplog.at_level(logging.WARNING, logger=_LOGGER_NAME),
        observe_pump(async_hook),
    ):
        _emit_pump_event(_DECLINE)

    reported = [
        record
        for record in caplog.records
        if record.__dict__.get("cuprum_action") == "pump_observer_returned_value"
    ]
    assert len(reported) == 1, (
        f"an awaitable return must be reported once, found {len(reported)}"
    )
    assert len(created) == 1, (
        f"the hook must have been invoked exactly once, found {len(created)}"
    )
    state = inspect.getcoroutinestate(created[0])
    assert state == inspect.CORO_CLOSED, (
        "the coroutine must be closed, or it resurfaces later as a 'never "
        f"awaited' warning detached from the event that produced it; found {state}"
    )


async def _emit_under_own_hook(
    hook: PumpHook,
    event: PumpEvent,
    barrier: asyncio.Barrier,
) -> tuple[PumpHook, ...]:
    """Register ``hook``, emit ``event`` while a sibling task is registered too.

    The caller can check what this task's context saw rather than only what its
    hook received.

    Returns
    -------
    tuple[PumpHook, ...]
        The hooks visible inside this task's registration.
    """
    with observe_pump(hook):
        # Both registrations are live at once before either emits. A registry
        # shared across tasks — a module global, or a hook list mutated in
        # place rather than replaced — would show both hooks here and deliver
        # each event to both.
        await barrier.wait()
        visible = current_pump_hooks()
        _emit_pump_event(event)
        # Hold the registration until the sibling has emitted, so neither
        # task's detach can tidy away the evidence before the other looks.
        await barrier.wait()
    return visible


async def _register_in_two_tasks() -> tuple[
    list[PumpEvent],
    list[PumpEvent],
    tuple[PumpHook, ...],
    tuple[PumpHook, ...],
]:
    """Run two concurrently registered tasks and return what each observed."""
    seen_a: list[PumpEvent] = []
    seen_b: list[PumpEvent] = []
    event_a = PumpEvent(
        phase="declined", reason=RustPumpDeclineReason.RAW_FD_UNAVAILABLE
    )
    event_b = PumpEvent(phase="failed_after_cancel")
    barrier = asyncio.Barrier(2)

    visible_a, visible_b = await asyncio.gather(
        _emit_under_own_hook(seen_a.append, event_a, barrier),
        _emit_under_own_hook(seen_b.append, event_b, barrier),
    )
    return seen_a, seen_b, visible_a, visible_b


def test_registrations_in_sibling_tasks_stay_isolated() -> None:
    """Two tasks registering concurrently never see each other's hooks.

    ``asyncio.create_task`` copies the current context, so a registration made
    inside a task belongs to that task alone. Every other test here registers
    in one context and would pass just as well against a module-level registry,
    which would cross-deliver events between concurrent pipelines — the case a
    library that observes pipelines actually meets.
    """
    seen_a, seen_b, visible_a, visible_b = asyncio.run(_register_in_two_tasks())

    assert len(seen_a) == 1, (
        f"task A's hook must receive exactly its own event, got {seen_a}"
    )
    assert len(seen_b) == 1, (
        f"task B's hook must receive exactly its own event, got {seen_b}"
    )
    assert seen_a[0].phase == "declined", (
        f"task A's hook received task B's event: {seen_a[0]}"
    )
    assert seen_b[0].phase == "failed_after_cancel", (
        f"task B's hook received task A's event: {seen_b[0]}"
    )
    assert len(visible_a) == 1, (
        f"task A must see only its own registration, found {visible_a}"
    )
    assert len(visible_b) == 1, (
        f"task B must see only its own registration, found {visible_b}"
    )
    assert set(visible_a).isdisjoint(visible_b), (
        f"the two tasks' hook sets must be disjoint, found {visible_a} and {visible_b}"
    )
    assert current_pump_hooks() == (), (
        "neither task's registration may survive into the parent context, "
        f"found {current_pump_hooks()}"
    )


def test_detaching_twice_is_harmless() -> None:
    """A second detach is a no-op rather than a context-var error."""
    registration = observe_pump(lambda _event: None)
    registration.detach()
    registration.detach()

    assert current_pump_hooks() == (), "the channel must be empty after detaching"
