"""Controlled race outcomes for the owned-handle lifetime-budget recipe.

Real children cannot arrange a child that exits inside the drain, a stop with a
recorded result, or a foreground wait that expires beside the watchdog. The
doubles here script those transitions deterministically, so the recipe's
precedence and recorded outcome are exercised rather than raced.

The process doubles come from :mod:`cuprum.unittests._running_command_support`;
the composition comes from :mod:`cuprum.unittests._lifetime_budget_support`,
so every case drives the published recipe and only the child is a double.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from cuprum._process_handle import settlement as settlement_module
from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_support import _bounded
from cuprum.unittests._running_command_support import (
    _EARLY_EXIT,
    _KILLED,
    _TERMINATED,
    _blocked,
    _handle,
    _probe_of,
    _StubProcess,
    _StubRunConfig,
)
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)

_DEADLINE = 0.05


def test_a_natural_exit_race_returns_the_child_outcome() -> None:
    """A child that exits while the watchdog waits is not a timeout."""
    process = _StubProcess()

    async def run_case() -> None:
        """Drive the natural-exit race against the double."""
        handle = _handle(process)
        with loop_task_exception_recorder() as loop_messages:

            async def interact() -> str:
                """End the child, then report that the interaction finished first."""
                process.exit_with(_EARLY_EXIT)
                await asyncio.sleep(0)
                return "finished first"

            value = await _bounded(
                handle,
                time.monotonic() + _DEADLINE * 20,
                interact,
            )
            assert value == "finished first"
            assert handle.result is not None
            assert handle.result.exit_code == _EARLY_EXIT
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_deadline_landing_during_the_drain_is_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positive deadline after the child exited records the child's own end.

    The drain is held open past the deadline by a slow consumer. The probe
    reports that the child has already exited, so the composition must wait for
    the settlement and return the result instead of publishing a timeout.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Drive the deadline-during-drain race against the double."""
        handle = _handle(process, _StubRunConfig(drain_delay=0.2))
        with loop_task_exception_recorder() as loop_messages:

            async def interact() -> str:
                """End the child and return while the slow drain runs."""
                process.exit_with(_EARLY_EXIT)
                process.kernel_exit_code = _EARLY_EXIT
                await asyncio.sleep(0)
                return "exited first"

            await _bounded(
                handle,
                time.monotonic() + _DEADLINE,
                interact,
            )
            assert handle.result is not None
            assert handle.result.exit_code == _EARLY_EXIT
            assert_owned_cleanup(loop_messages)

    monkeypatch.setattr(
        settlement_module,
        "_observed_exit_code",
        _probe_of(process),
    )
    asyncio.run(run_case())


@pytest.mark.parametrize(
    ("stop_name", "expected"),
    [("terminate", _TERMINATED), ("kill", _KILLED)],
)
def test_an_explicit_stop_racing_the_watchdog_records_its_result(
    stop_name: str,
    expected: int,
) -> None:
    """A caller's stop settles the run before the watchdog can expire."""
    process = _StubProcess()

    async def run_case() -> None:
        """Drive the explicit-stop race against the double."""
        handle = _handle(process)
        with loop_task_exception_recorder() as loop_messages:

            async def interact() -> int:
                """Call the handle stop and return its exit code."""
                stop = getattr(handle, stop_name)
                result = await stop()
                return result.exit_code

            value = await _bounded(
                handle,
                time.monotonic() + _DEADLINE * 20,
                interact,
            )
            assert value == expected, (
                "the kept interaction must deliver the stop's exit code"
            )
            assert handle.result is not None
            assert handle.result.exit_code == expected
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_zero_budget_stops_the_child_once() -> None:
    """An already-elapsed budget expires without waiting for the child."""
    process = _StubProcess()

    async def run_case() -> None:
        """Expire a zero budget against a live double."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)
            with pytest.raises(TimeoutExpired) as raised:
                await _bounded(handle, time.monotonic(), _blocked)
            assert raised.value.timeout == pytest.approx(0.0)
            assert process.terminate_calls == 1, (
                f"the child must be stopped once, got {process.terminate_calls}"
            )
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_foreground_wait_timeout_is_the_block_error() -> None:
    """A wait timeout that expires first is the interaction's error.

    A foreground ``wait(timeout=...)`` is an interaction operation. Its expiry
    stops the child and raises to its own caller; the watchdog then completes
    with the recorded result, so the expiry is ranked as the block error rather
    than replaced by a second timeout.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Expire a foreground wait under a generous watchdog budget."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)

            async def interact() -> None:
                """Wait with an already-elapsed deadline."""
                await handle.wait(timeout=0)

            with pytest.raises(TimeoutExpired) as raised:
                await _bounded(handle, time.monotonic() + 30.0, interact)
            assert raised.value.timeout == pytest.approx(0.0)
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_value_returned_after_the_watchdog_is_kept() -> None:
    """A successful interaction value survives a watchdog that finished first.

    The interaction stops the child, then finishes shortly after the watchdog
    returns the recorded result. The join must keep its value instead of
    returning ``None``.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Stop the child, then return a value after the watchdog completes."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))

            async def interact() -> str:
                """Stop the child, pause, and return a value."""
                await asyncio.sleep(0.02)
                await handle.terminate()
                await asyncio.sleep(0.05)
                return "late value"

            value = await _bounded(handle, time.monotonic() + 30.0, interact)
            assert value == "late value"
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_foreground_expiry_survives_a_long_unwind() -> None:
    """A foreground expiry is preserved however long its cleanup takes.

    The foreground wait expires, then holds its unwinding past any fixed
    window before re-raising the original exception. The composition joins it
    rather than cancelling it, so the original ``TimeoutExpired`` is delivered.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Hold the foreground cleanup past any scheduling window."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)
            original: list[TimeoutExpired] = []
            unwound = asyncio.Event()

            async def interact() -> None:
                """Expire, hold the cleanup, then re-raise the original error."""
                try:
                    await handle.wait(timeout=0)
                except TimeoutExpired as expired:
                    original.append(expired)
                    raise
                finally:
                    await asyncio.sleep(0.4)
                    unwound.set()

            with pytest.raises(TimeoutExpired) as raised:
                await _bounded(handle, time.monotonic() + 30.0, interact)
            assert original, "the foreground wait must have expired"
            assert raised.value is original[0], (
                "the original foreground expiry must be the one raised"
            )
            assert unwound.is_set(), "the composition must wait for the cleanup"
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_foreground_expiry_is_delivered_before_the_join() -> None:
    """A foreground expiry unwinding beside the watchdog is not discarded.

    The foreground wait stops the child and raises, but its cleanup is still
    unwinding when the watchdog returns the recorded result. The composition
    joins it, so the expiry is delivered as the block error.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Expire a foreground wait, then delay its unwinding past the watchdog."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)

            async def interact() -> None:
                """Expire, then take long enough for the watchdog to finish first."""
                try:
                    await handle.wait(timeout=0)
                finally:
                    await asyncio.sleep(0.05)
                    raise TimeoutExpired(
                        cmd=("foreground",),
                        timeout=0.0,
                        output="",
                        stderr="",
                    )

            with pytest.raises(TimeoutExpired) as raised:
                await _bounded(handle, time.monotonic() + 30.0, interact)
            assert raised.value.timeout == pytest.approx(0.0)
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())
