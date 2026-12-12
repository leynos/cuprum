"""Descendant ownership and reclaim for the lifetime-budget recipe.

``INHERIT`` documents its containment limit: expiry stops the direct child and
leaves a pipe-holding descendant behind, which the case asserts and then kills.
``OWN_GROUP`` reaches that descendant through the child's group. The readiness
step records a descendant with the external guard; if no identity-safe handle
can be retained, the direct child is asked to reclaim its own descendant and
acknowledge the reap before the ownership context terminates it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv starts a controlled sleeper.
import sys
import time
import typing as typ
from pathlib import Path

import pytest

from cuprum import ExecutionContext, ProcessGroupPolicy
from cuprum.sh import SignalAfterExitError
from cuprum.unittests._lifetime_budget_launch_support import _Launch
from cuprum.unittests.test_running_command_lifetime_budget import (
    _BUDGET_S,
    _EXTERNAL_BOUND_S,
    _GRACE_S,
    _PYTHON,
    _STOPPED,
    _arm_after_ready,
    _context,
)
from tests.helpers.lifetime_cleanup import (
    ExternalWatchdog,
    ReclaimUnconfirmedError,
    pidfds_available,
)
from tests.helpers.live_byte_support import has_ended, wait_ended
from tests.helpers.process_exit import ExitObservation, observe_exit
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)
from tests.helpers.timeouts import (
    pipe_holding_child_argv,
    wait_for_pid_file,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import SafeCmd

pytestmark = [
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="the lifetime recipe's real-child cases need POSIX signals",
    ),
    pytest.mark.skipif(
        not pidfds_available(),
        reason="ExternalWatchdog requires identity-safe pidfds",
    ),
]


def test_inherit_expiry_leaves_a_pipe_holding_descendant(tmp_path: Path) -> None:
    """``INHERIT`` stops the direct child and leaves its descendant behind.

    That is the documented containment limit rather than a leak the recipe can
    fix: no process group is signalled, so a descendant holding the inherited
    pipes survives. The case asserts the survivor explicitly and then kills it,
    so the external watchdog and the leak check can still insist the direct
    child and the run's own tasks are gone.
    """
    pid_file = tmp_path / "grandchild.pid"
    with ExternalWatchdog(_EXTERNAL_BOUND_S, context="INHERIT descendant") as guard:

        async def run_case() -> None:
            """Expire an INHERIT run and inspect the surviving descendant."""
            with loop_task_exception_recorder() as loop_messages:
                handles: list[RunningCommand] = []
                watch = _DescendantWatch(
                    pid_file=pid_file,
                    guard=guard,
                    context="INHERIT",
                    handles=handles,
                    descendants=[],
                    descendant_starts=[],
                    reclaim=True,
                )
                handle, expiry = await _arm_after_ready(
                    _reclaim_launch(
                        watch,
                        _PYTHON(*pipe_holding_child_argv(pid_file)),
                        _context(),
                    ),
                    _record_descendant(watch),
                    _wait_for_descendant,
                    budget=_BUDGET_S,
                )
                descendant = wait_for_pid_file(pid_file, seconds=5, context="INHERIT")
                assert expiry is not None
                recorded = handle.result
                assert recorded is not None, "the stopped child must be recorded"
                assert recorded.exit_code in _STOPPED
                assert observe_exit(descendant, timeout=5.0) is (
                    ExitObservation.RUNNING
                ), (
                    "INHERIT signals no group, so the pipe-holding descendant "
                    "survives in a running state; a zombie would mean a "
                    "regression reclaimed it, contradicting the documented limit"
                )
                assert_owned_cleanup(loop_messages)
                _kill_descendant(guard, descendant)
                assert wait_ended(descendant, 5.0), (
                    "the killed descendant must count as ended even if its "
                    "adopter has not reaped the zombie yet"
                )

        asyncio.run(run_case())


def test_own_group_expiry_reclaims_a_pipe_holding_descendant(
    tmp_path: Path,
) -> None:
    """``OWN_GROUP`` reaches a descendant that stayed in the child's group.

    The same child as the ``INHERIT`` case is spawned as a group leader, so the
    expiry's escalation reaches the descendant and the drain does not have to
    wait out the pipe.
    """
    pid_file = tmp_path / "grandchild.pid"
    with ExternalWatchdog(_EXTERNAL_BOUND_S, context="OWN_GROUP descendant") as guard:

        async def run_case() -> None:
            """Expire an OWN_GROUP run and inspect the reclaimed descendant."""
            with loop_task_exception_recorder() as loop_messages:
                context = ExecutionContext(
                    cancel_grace=_GRACE_S,
                    process_group=ProcessGroupPolicy.OWN_GROUP,
                )
                handles: list[RunningCommand] = []
                watch = _DescendantWatch(
                    pid_file=pid_file,
                    guard=guard,
                    context="OWN_GROUP",
                    handles=handles,
                    descendants=[],
                    descendant_starts=[],
                    reclaim=False,
                )
                handle, expiry = await _arm_after_ready(
                    _reclaim_launch(
                        watch,
                        _PYTHON(*pipe_holding_child_argv(pid_file)),
                        context,
                    ),
                    _record_descendant(watch),
                    _wait_for_descendant,
                    budget=_BUDGET_S,
                )
                descendant = wait_for_pid_file(pid_file, seconds=5, context="OWN_GROUP")
                assert expiry is not None
                recorded = handle.result
                assert recorded is not None, "the stopped child must be recorded"
                assert recorded.exit_code in _STOPPED
                assert wait_ended(descendant, 5.0), (
                    "the owned group's descendant must end, allowing a zombie "
                    "left to an adopter that has not reaped it yet"
                )
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())


class _DescendantWatch(typ.NamedTuple):
    """What one readiness step needs to register a descendant."""

    pid_file: Path
    guard: ExternalWatchdog
    context: str
    handles: list[RunningCommand]
    descendants: list[int]
    descendant_starts: list[str | None]
    reclaim: bool


def _record_descendant(
    watch: _DescendantWatch,
) -> cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, None]]:
    """Return a readiness step that records the descendant with the guard.

    If no identity-safe handle can be retained for the descendant, a
    ``reclaim`` step asks the direct child to kill and reap its own descendant
    before the failure propagates. Group ownership does not need that route:
    the ownership context's group teardown is the cleanup under test.

    Returns
    -------
    cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, None]]
        The readiness coroutine that records the descendant.
    """

    def read_and_record() -> None:
        """Read the descendant's pid file and register it in this worker."""
        descendant = wait_for_pid_file(
            watch.pid_file,
            seconds=10,
            context=f"{watch.context} descendant",
        )
        watch.descendants.append(descendant)
        watch.descendant_starts.append(_process_start_time(descendant))
        watch.guard.record(descendant, owned=False)

    reclaiming = False

    async def ready() -> None:
        """Wait for the descendant to be recorded by the worker."""
        nonlocal reclaiming
        worker = asyncio.ensure_future(asyncio.to_thread(read_and_record))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            # The worker may still reveal or register the descendant. Protect
            # the parent while it is joined; an unconfirmed reclaim raises the
            # sentinel and leaves reclaiming true for the guard.
            reclaiming = watch.reclaim
            reclaiming = await _finish_cancelled_registration(watch, worker)
            raise
        except BaseException:
            # Any worker failure may hide a descendant the worker never
            # registered; confirm the parent's cleanup before the ownership
            # context terminates it. The original failure is re-raised once
            # the reclaim is confirmed.
            reclaiming = watch.reclaim
            if watch.reclaim:
                await _reclaim_descendant(watch)
            raise
        finally:
            _cancel_reclaim(watch, _parent_pid(watch), reclaiming)

    return ready


async def _finish_cancelled_registration(
    watch: _DescendantWatch,
    worker: asyncio.Task[None],
) -> bool:
    """Join a cancelled registration worker; report whether to keep protection."""
    try:
        await _await_shielded(worker, None)
    except BaseException:  # ruff: ignore[blind-except] - cleanup runs before the failure is replaced
        # Any worker failure may hide a descendant the worker never registered.
        # A reclaim-enabled watch must confirm the parent's cleanup before the
        # caller's cancellation may let the ownership context terminate it.
        if not watch.reclaim:
            return False
        await _reclaim_descendant(watch)
    return False


def _parent_pid(watch: _DescendantWatch) -> int | None:
    """Return the recorded direct child's PID, when it has one."""
    return watch.handles[0].pid if watch.handles else None


def _cancel_reclaim(
    watch: _DescendantWatch,
    parent_pid: int | None,
    reclaiming: bool,
) -> None:
    """Cancel an expectation that no longer applies."""
    if reclaiming or not watch.reclaim:
        return
    if parent_pid is not None:
        watch.guard.cancel_reclaim(parent_pid)


def _reclaim_marker(pid_file: Path) -> Path:
    """Return the acknowledgement the pipe-holding child writes after a reap."""
    return pid_file.with_name(pid_file.name + ".reclaimed")


def _reclaim_control(pid_file: Path) -> Path:
    """Return the control file the pipe-holding child polls for a reclaim."""
    return pid_file.with_name(pid_file.name + ".reclaim")


def _request_reclaim(pid_file: Path) -> None:
    """Ask the pipe-holding child to reclaim through its control file."""
    with contextlib.suppress(OSError):
        _reclaim_control(pid_file).write_text("reclaim", encoding="utf-8")


async def _signal_child(watch: _DescendantWatch) -> None:
    """Ask the direct child to reclaim through its signal handler.

    A refused or undeliverable signal is not a failed reclaim: the control
    file still requests it, so the acknowledgement wait must continue.
    """
    with contextlib.suppress(SignalAfterExitError, PermissionError):
        await watch.handles[0].signal(signal.SIGUSR1)


def _wait_for_marker(marker: Path, *, seconds: float) -> bool:
    """Wait up to *seconds* for *marker*, reporting whether it appeared."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if marker.exists():
            return True
        time.sleep(0.02)
    return marker.exists()


async def _await_shielded[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
) -> tuple[T, asyncio.CancelledError | None]:
    """Wait for *task* through caller cancellation, retaining its first request."""
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                cancellation = cancellation or exc
        return task.result(), cancellation
    finally:
        if not task.done():
            task.cancel()


async def _await_reclaim(
    ack: Path,
    cancellation: asyncio.CancelledError | None,
    *,
    seconds: float = 15.0,
) -> tuple[bool, asyncio.CancelledError | None]:
    """Wait for *ack* through caller cancellation, reporting its observation.

    The wait runs in a worker and is shielded on every retry, so a caller
    cancellation cannot abandon the acknowledgement while the parent is still
    reaping. The first cancellation is returned for the caller to re-raise
    once the cleanup has completed.

    Returns
    -------
    tuple[bool, asyncio.CancelledError | None]
        Whether the acknowledgement appeared, and the first caller
        cancellation absorbed while waiting.
    """
    waiter = asyncio.ensure_future(
        asyncio.to_thread(_wait_for_marker, ack, seconds=seconds)
    )
    observed, cancellation = await _await_shielded(waiter, cancellation)
    return bool(observed), cancellation


def _process_start_time(pid: int) -> str | None:
    """Return the procfs start time for *pid*, or ``None`` if unreadable."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    end = stat.rfind(")")
    if end == -1:
        return None
    fields = stat[end + 1 :].split()
    return fields[19] if len(fields) > 19 else None


def _kill_retried_descendant(watch: _DescendantWatch) -> bool:
    """Retry an identity-verified pidfd for the descendant after a missing ack."""
    if not watch.descendants:
        return False
    descendant = watch.descendants[-1]
    start = watch.descendant_starts[-1] if watch.descendant_starts else None
    if start is None:
        return False
    if has_ended(descendant, timeout=1.0):
        return True
    try:
        pidfd = os.pidfd_open(descendant)
    except OSError:
        return False
    try:
        if _process_start_time(descendant) != start:
            # The original PID holder is gone; never signal a replacement.
            return has_ended(descendant, timeout=1.0)
        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    finally:
        os.close(pidfd)
    return wait_ended(descendant, 5.0)


async def _reclaim_descendant(watch: _DescendantWatch) -> None:
    """Ask the direct child to kill and reap its descendant via ``SIGUSR1``.

    The child is the descendant's own parent, so the kill inside it cannot
    address a recycled PID. The handler writes an acknowledgement only after
    the reap, and this waits through caller cancellation before the readiness
    error lets the ownership context terminate the parent. If the parent does
    not acknowledge, a fresh pidfd is retained for the descendant and used for
    cleanup. A child that has already exited has no descendant left to reclaim
    through the parentage route.

    Raises
    ------
    ReclaimUnconfirmedError
        If neither the parent's acknowledgement nor the pidfd fallback
        confirmed the descendant's cleanup. The parent is left running.
    """
    if not watch.handles:
        return
    ack = _reclaim_marker(watch.pid_file)
    request = asyncio.ensure_future(asyncio.to_thread(_request_reclaim, watch.pid_file))
    _, cancellation = await _await_shielded(request, None)
    signal_task = asyncio.ensure_future(_signal_child(watch))
    _, cancellation = await _await_shielded(signal_task, cancellation)
    acknowledged, cancellation = await _await_reclaim(ack, cancellation)
    if not acknowledged:
        worker = asyncio.ensure_future(
            asyncio.to_thread(_kill_retried_descendant, watch)
        )
        acknowledged, cancellation = await _await_shielded(worker, cancellation)
    if not acknowledged:
        # The parent is the only remaining identity-safe route. Give a delayed
        # handler a second, longer window before the ownership context is
        # allowed to terminate it.
        acknowledged, cancellation = await _await_reclaim(
            ack, cancellation, seconds=30.0
        )
    if not acknowledged:
        message = (
            f"the direct child did not acknowledge the reclaim at {ack}; "
            "it is left running so it can still reap the descendant"
        )
        raise ReclaimUnconfirmedError(message)
    if cancellation is not None:
        raise cancellation


def _recording_observer(
    guard: ExternalWatchdog,
    handles: list[RunningCommand],
    reclaim_ack: Path | None = None,
) -> cabc.Callable[[RunningCommand], None]:
    """Return an observer that records the direct child and keeps its handle.

    Passing ``reclaim_ack`` registers the parent's pending reclaim in the step
    that records it, so the guard's expiry can never observe the parent without
    knowing it may still be the only identity-safe route to its descendant.

    Returns
    -------
    cabc.Callable[[RunningCommand], None]
        The observer that records each started direct child.
    """

    def observe(handle: RunningCommand) -> None:
        """Keep the handle and record its child with the guard."""
        handles.append(handle)
        guard.record(handle.pid, reclaim_ack=reclaim_ack)

    return observe


def _reclaim_launch(
    watch: _DescendantWatch,
    command: SafeCmd,
    context: ExecutionContext,
) -> _Launch:
    """Build a launch that reclaims through its parent if its observer fails.

    Returns
    -------
    _Launch
        The launch, carrying the parent's reclaim expectation and failed-start
        hook when the watch is reclaim-enabled.
    """

    async def reclaim(_handle: RunningCommand) -> None:
        """Reclaim the descendant before the observer failure settles."""
        await _reclaim_descendant(watch)

    ack = _reclaim_marker(watch.pid_file) if watch.reclaim else None
    return _Launch(
        command,
        context,
        _recording_observer(watch.guard, watch.handles, ack),
        on_failed_start=reclaim if watch.reclaim else None,
    )


async def _wait_for_descendant() -> None:
    """Block until the composition cancels this interaction."""
    await asyncio.Event().wait()


def _kill_descendant(guard: ExternalWatchdog, pid: int) -> None:
    """Kill a descendant through the guard's retained identity-safe handle."""
    assert guard.kill(pid), "the descendant must have a retained pidfd"


def test_the_reclaim_acknowledgement_survives_cancellation(tmp_path: Path) -> None:
    """A cancellation cannot abandon the wait for the parent's acknowledgement."""

    async def run_case() -> None:
        """Cancel the waiter while the acknowledgement is still delayed."""
        ack = tmp_path / "late.reclaimed"

        async def write_later() -> None:
            """Write the acknowledgement after the cancellation is delivered."""
            await asyncio.sleep(0.2)
            ack.write_text("reclaimed", encoding="utf-8")

        writer = asyncio.create_task(write_later())
        waiter = asyncio.create_task(_await_reclaim(ack, None))
        await asyncio.sleep(0.05)
        waiter.cancel("caller cancel")
        observed, cancellation = await waiter
        await writer
        assert observed, "the acknowledgement must survive the cancellation"
        assert cancellation is not None, "the cancellation must be retained"
        assert cancellation.args == ("caller cancel",)

    asyncio.run(run_case())


class _NoopHandle:
    """Handle double whose reclaim request is never acknowledged."""

    async def signal(self, _signal_number: int) -> None:
        """Accept the request without writing an acknowledgement."""
        await asyncio.sleep(0)


def test_a_missing_ack_falls_back_to_a_retained_pidfd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parent that never acknowledges leaves the pidfd retry to clean up."""
    monkeypatch.setattr(
        sys.modules[__name__],
        "_wait_for_marker",
        lambda *_args, **_kwargs: False,
    )
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            with ExternalWatchdog(30.0, context="retried descendant") as guard:
                watch = _DescendantWatch(
                    pid_file=tmp_path / "missing.pid",
                    guard=guard,
                    context="retried",
                    handles=[typ.cast("RunningCommand", _NoopHandle())],
                    descendants=[child.pid],
                    descendant_starts=[_process_start_time(child.pid)],
                    reclaim=True,
                )
                asyncio.run(_reclaim_descendant(watch))
                assert wait_ended(child.pid, 5.0), (
                    "the retried pidfd must stop the descendant"
                )
        finally:
            if child.poll() is None:
                child.kill()


def test_the_fallback_refuses_a_pid_whose_start_time_changed(
    tmp_path: Path,
) -> None:
    """A fresh pidfd is not signalled when the PID no longer matches its start."""
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            with ExternalWatchdog(30.0, context="changed start") as guard:
                watch = _DescendantWatch(
                    pid_file=tmp_path / "missing.pid",
                    guard=guard,
                    context="changed",
                    handles=[],
                    descendants=[child.pid],
                    descendant_starts=["not-the-recorded-start"],
                    reclaim=True,
                )
                assert not _kill_retried_descendant(watch), (
                    "the fallback must refuse an unverified PID"
                )
                assert observe_exit(child.pid, timeout=5.0) is (
                    ExitObservation.RUNNING
                ), "an unverified PID must never be signalled"
        finally:
            if child.poll() is None:
                child.kill()


def test_the_fallback_cleanup_survives_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation cannot abandon the fallback worker before it finishes."""
    monkeypatch.setattr(
        sys.modules[__name__],
        "_wait_for_marker",
        lambda *_args, **_kwargs: False,
    )
    completed: list[bool] = []

    def slow_cleanup(_watch: _DescendantWatch) -> bool:
        """Hold the fallback open long enough for the cancellation to land."""
        time.sleep(0.2)
        completed.append(True)
        return True

    monkeypatch.setattr(
        sys.modules[__name__],
        "_kill_retried_descendant",
        slow_cleanup,
    )

    async def run_case() -> None:
        """Cancel the reclaim while the fallback worker is still running."""
        watch = _DescendantWatch(
            pid_file=tmp_path / "missing.pid",
            guard=typ.cast("ExternalWatchdog", object()),
            context="cancelled fallback",
            handles=[typ.cast("RunningCommand", _NoopHandle())],
            descendants=[],
            descendant_starts=[],
            reclaim=True,
        )
        task = asyncio.create_task(_reclaim_descendant(watch))
        await asyncio.sleep(0.05)
        task.cancel("caller cancel")
        with pytest.raises(asyncio.CancelledError) as raised:
            await task
        assert completed == [True], "the fallback worker must finish"
        assert raised.value.args == ("caller cancel",)

    asyncio.run(run_case())


def test_an_unconfirmed_reclaim_does_not_terminate_the_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both reclaim routes failing raises a distinct error, not a termination."""
    monkeypatch.setattr(
        sys.modules[__name__],
        "_wait_for_marker",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        sys.modules[__name__],
        "_kill_retried_descendant",
        lambda _watch: False,
    )

    async def run_case() -> None:
        """Fail both routes and inspect the reported error."""
        watch = _DescendantWatch(
            pid_file=tmp_path / "missing.pid",
            guard=typ.cast("ExternalWatchdog", object()),
            context="unconfirmed",
            handles=[typ.cast("RunningCommand", _NoopHandle())],
            descendants=[],
            descendant_starts=[],
            reclaim=True,
        )
        with pytest.raises(ReclaimUnconfirmedError):
            await _reclaim_descendant(watch)

    asyncio.run(run_case())


def test_the_control_file_reclaims_without_a_signal(tmp_path: Path) -> None:
    """The control file reclaims through the parent when no signal is delivered."""
    pid_file = tmp_path / "control.pid"

    async def run_case() -> None:
        """Reclaim through the control file with a handle that sends no signal."""
        handle = await _PYTHON(*pipe_holding_child_argv(pid_file)).start(
            context=ExecutionContext(cancel_grace=_GRACE_S)
        )
        try:
            descendant = wait_for_pid_file(
                pid_file,
                seconds=10,
                context="control file",
            )
            with ExternalWatchdog(30.0, context="control file") as guard:
                watch = _DescendantWatch(
                    pid_file=pid_file,
                    guard=guard,
                    context="control",
                    handles=[typ.cast("RunningCommand", _NoopHandle())],
                    descendants=[],
                    descendant_starts=[],
                    reclaim=True,
                )
                await _reclaim_descendant(watch)
            assert _reclaim_marker(pid_file).exists(), (
                "the parent must acknowledge the control-file reclaim"
            )
            assert wait_ended(descendant, 5.0), (
                "the parent must kill and reap its descendant"
            )
        finally:
            if handle.result is None:
                await handle.kill()
            await handle.__aexit__(None, None, None)

    asyncio.run(run_case())
