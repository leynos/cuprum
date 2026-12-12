"""Barriers around an INHERIT descendant's reclaim.

A readiness step that is cancelled while its registration worker is still
running, that fails while its first reclaim request is in flight, or whose
worker fails without cancellation must not let the ownership context terminate
the parent before the descendant is reclaimed. Each case holds the worker at a
barrier, so the ordering is deterministic rather than a race.
"""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv starts a controlled fixture
import sys
import threading
import typing as typ

import pytest

from cuprum import ExecutionContext
from cuprum.unittests import (
    test_running_command_lifetime_budget_descendants as descendant_support,
)
from cuprum.unittests._lifetime_budget_launch_support import _Launch, _start_launch
from cuprum.unittests.test_running_command_lifetime_budget import (
    _BUDGET_S,
    _GRACE_S,
    _PYTHON,
    _arm_after_ready,
)
from cuprum.unittests.test_running_command_lifetime_budget_descendants import (
    _DescendantWatch,
    _reclaim_launch,
    _reclaim_marker,
    _record_descendant,
    _wait_for_descendant,
)
from tests.helpers.lifetime_cleanup import (
    ExternalCleanupUnavailableError,
    ExternalWatchdog,
    ReclaimUnconfirmedError,
    pidfds_available,
)
from tests.helpers.live_byte_support import has_ended, wait_ended
from tests.helpers.pipe_holding_child_support import (
    PIPE_HOLDING_GRANDCHILD_SOURCE,
    PIPE_HOLDING_PARENT_SOURCE,
)
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)
from tests.helpers.timeouts import (
    pipe_holding_child_argv,
    wait_for_pid_file,
    wait_for_process_death,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum._process_handle.state import RunningCommand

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


def _make_watch(
    pid_file: Path,
    guard: ExternalWatchdog,
    handles: list[RunningCommand],
    context: str,
) -> _DescendantWatch:
    """Build the reclaim-enabled watch shared by both regressions."""
    return _DescendantWatch(
        pid_file=pid_file,
        guard=guard,
        context=context,
        handles=handles,
        descendants=[],
        descendant_starts=[],
        reclaim=True,
    )


def _launch_for(watch: _DescendantWatch) -> _Launch:
    """Start the pipe-holding child with an immediate reclaim delay."""
    return _reclaim_launch(
        watch,
        _PYTHON(*pipe_holding_child_argv(watch.pid_file)),
        ExecutionContext(
            cancel_grace=_GRACE_S,
            env={"CUPRUM_RECLAIM_DELAY": "0"},
        ),
    )


def _assert_parent_survives(pid: int) -> None:
    """Require the parent to still be running, not a zombie or reaped."""
    assert not has_ended(pid, timeout=0.5), (
        "the parent must not be terminated while cleanup is unconfirmed"
    )


async def _cancel_at_barrier(
    watch: _DescendantWatch,
    barrier: threading.Event,
    release: threading.Event,
) -> None:
    """Run readiness, cancel it at *barrier*, and require the reclaim."""
    with loop_task_exception_recorder() as loop_messages:
        task = asyncio.create_task(
            _arm_after_ready(
                _launch_for(watch),
                _record_descendant(watch),
                _wait_for_descendant,
                budget=_BUDGET_S,
            )
        )
        try:
            assert await asyncio.to_thread(barrier.wait, 10.0), (
                f"the {watch.context} barrier must be reached"
            )
            task.cancel()
            await asyncio.sleep(0.1)
            assert watch.handles, "the direct child must have been recorded"
            parent = watch.handles[0].pid
            assert parent is not None, "the child must report a PID"
            _assert_parent_survives(parent)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        descendant = wait_for_pid_file(
            watch.pid_file,
            seconds=5,
            context=watch.context,
        )
        assert _reclaim_marker(watch.pid_file).exists(), (
            "the parent must acknowledge the reclaim after cancellation"
        )
        wait_for_process_death(parent)
        wait_for_process_death(descendant, context=f"{watch.context} reclaim")
        assert_owned_cleanup(loop_messages)


def _first_open_refused(opened: list[int]) -> cabc.Callable[..., int]:
    """Return an opener that admits the parent and refuses the descendant."""
    real_open = os.pidfd_open

    def open_handle(pid: int, *flags: int) -> int:
        """Admit one registration handle, then refuse the next."""
        if flags:
            return int(real_open(pid, *flags))
        if opened:
            raise OSError(errno.EMFILE, "too many open files")
        descriptor = int(real_open(pid))
        opened.append(pid)
        return descriptor

    return open_handle


@pytest.mark.timeout(0)  # the external guard bounds this case
def test_cancelling_registration_reclaims_before_terminating_the_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled registration worker still lets the parent reclaim."""
    pid_file = tmp_path / "cancelled-registration.pid"
    real_open = os.pidfd_open
    opened: list[int] = []
    attempted = threading.Event()
    release = threading.Event()

    def blocking_open(pid: int, *flags: int) -> int:
        """Admit the parent's handle, then hold the descendant attempt."""
        if flags:
            return int(real_open(pid, *flags))
        if opened:
            attempted.set()
            release.wait(timeout=10)
            raise OSError(errno.EMFILE, "too many open files")
        descriptor = int(real_open(pid))
        opened.append(pid)
        return descriptor

    monkeypatch.setattr(os, "pidfd_open", blocking_open)
    handles: list[RunningCommand] = []
    with ExternalWatchdog(60.0, context="cancelled registration") as guard:

        async def run_case() -> None:
            """Cancel readiness while the registration worker is held."""
            watch = _make_watch(
                pid_file,
                guard,
                handles,
                "cancelled registration",
            )
            await _cancel_at_barrier(watch, attempted, release)

        asyncio.run(run_case())


@pytest.mark.timeout(0)  # the external guard bounds this case
def test_cancelling_the_reclaim_request_still_waits_for_its_ack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation during the reclaim request still completes the reclaim."""
    pid_file = tmp_path / "cancelled-reclaim.pid"
    opened: list[int] = []
    request_started = threading.Event()
    request_release = threading.Event()
    real_request = descendant_support._request_reclaim

    def blocking_request(target: Path) -> None:
        """Hold the control-file request until the test releases it."""
        request_started.set()
        request_release.wait(timeout=10)
        real_request(target)

    monkeypatch.setattr(
        descendant_support,
        "_request_reclaim",
        blocking_request,
    )
    monkeypatch.setattr(os, "pidfd_open", _first_open_refused(opened))
    handles: list[RunningCommand] = []
    with ExternalWatchdog(60.0, context="cancelled reclaim") as guard:

        async def run_case() -> None:
            """Cancel readiness while the first reclaim request is held."""
            watch = _make_watch(
                pid_file,
                guard,
                handles,
                "cancelled reclaim",
            )
            await _cancel_at_barrier(watch, request_started, request_release)

        asyncio.run(run_case())


@pytest.mark.timeout(0)  # the external guard bounds this case
def test_cancelling_a_failing_registration_still_reclaims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled worker's non-pidfd failure still confirms the reclaim."""
    pid_file = tmp_path / "failing-registration.pid"
    attempted = threading.Event()
    release = threading.Event()

    def failing_wait(target: Path, **_: object) -> int:
        """Hold the worker until the descendant exists, then fail unrecorded."""
        attempted.set()
        release.wait(timeout=10)
        wait_for_pid_file(target, seconds=10, context="failing registration")
        message = "the descendant was not recorded"
        raise AssertionError(message)

    monkeypatch.setattr(descendant_support, "wait_for_pid_file", failing_wait)
    opened: list[int] = []
    monkeypatch.setattr(os, "pidfd_open", _first_open_refused(opened))
    handles: list[RunningCommand] = []
    with ExternalWatchdog(60.0, context="failing registration") as guard:

        async def run_case() -> None:
            """Cancel readiness while the worker is about to fail."""
            watch = _make_watch(
                pid_file,
                guard,
                handles,
                "failing registration",
            )
            await _cancel_at_barrier(watch, attempted, release)

        asyncio.run(run_case())


@pytest.mark.timeout(0)  # the external guard bounds this case
def test_a_failed_registration_still_reclaims_before_terminating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker failure without cancellation still confirms the reclaim."""
    pid_file = tmp_path / "failed-registration.pid"
    read = threading.Event()
    release = threading.Event()

    def failing_start_time(pid: int) -> str | None:
        """Hold the worker after the descendant exists, then fail."""
        read.set()
        release.wait(timeout=10)
        message = f"the descendant {pid} start time is unreadable"
        raise RuntimeError(message)

    monkeypatch.setattr(
        descendant_support,
        "_process_start_time",
        failing_start_time,
    )
    opened: list[int] = []
    monkeypatch.setattr(os, "pidfd_open", _first_open_refused(opened))
    handles: list[RunningCommand] = []
    with ExternalWatchdog(60.0, context="failed registration") as guard:

        async def run_case() -> None:
            """Fail registration after the descendant's pid file appears."""
            with loop_task_exception_recorder() as loop_messages:
                watch = _make_watch(
                    pid_file,
                    guard,
                    handles,
                    "failed registration",
                )
                task = asyncio.create_task(
                    _arm_after_ready(
                        _launch_for(watch),
                        _record_descendant(watch),
                        _wait_for_descendant,
                        budget=_BUDGET_S,
                    )
                )
                try:
                    assert await asyncio.to_thread(read.wait, 10.0), (
                        "the worker must read the existing descendant"
                    )
                    assert pid_file.exists(), (
                        "the descendant must exist before the worker fails"
                    )
                    assert handles, "the direct child must have been recorded"
                    parent = handles[0].pid
                    assert parent is not None, "the child must report a PID"
                    _assert_parent_survives(parent)
                finally:
                    release.set()
                with pytest.raises(RuntimeError, match="start time"):
                    await task
                descendant = wait_for_pid_file(
                    pid_file,
                    seconds=5,
                    context="failed registration",
                )
                assert _reclaim_marker(pid_file).exists(), (
                    "the parent must acknowledge the reclaim after a worker failure"
                )
                wait_for_process_death(parent)
                wait_for_process_death(descendant, context="failed registration")
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())


class _PermissionDeniedHandle:
    """Handle double whose reclaim signal is refused."""

    async def signal(self, _signal_number: int) -> None:
        """Refuse the reclaim signal."""
        message = "signal delivery is not permitted"
        raise PermissionError(message)


def test_a_refused_signal_still_waits_for_the_control_file(
    tmp_path: Path,
) -> None:
    """A refused SIGUSR1 still waits for the control-file acknowledgement."""
    pid_file = tmp_path / "refused-signal.pid"
    with (
        ExternalWatchdog(30.0, context="refused signal") as guard,
        subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv runs the fixture
            [
                sys.executable,
                "-c",
                PIPE_HOLDING_PARENT_SOURCE,
                PIPE_HOLDING_GRANDCHILD_SOURCE,
                str(pid_file),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as child,
    ):
        try:
            descendant = wait_for_pid_file(
                pid_file,
                seconds=10,
                context="refused signal",
            )
            guard.record(child.pid)
            guard.record(descendant, owned=False)
            watch = _DescendantWatch(
                pid_file=pid_file,
                guard=guard,
                context="refused signal",
                handles=[typ.cast("RunningCommand", _PermissionDeniedHandle())],
                descendants=[descendant],
                descendant_starts=[descendant_support._process_start_time(descendant)],
                reclaim=True,
            )
            try:
                asyncio.run(descendant_support._reclaim_descendant(watch))
            except ReclaimUnconfirmedError:
                guard.kill(descendant)
                guard.kill(child.pid)
                raise
            assert _reclaim_marker(pid_file).exists(), (
                "the control file must still produce an acknowledgement"
            )
            assert wait_ended(descendant, 5.0), "the parent must reap its descendant"
            child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()


@pytest.mark.timeout(0)  # the external guard bounds this case
def test_a_failed_parent_registration_reclaims_its_descendant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An observer failure before the parent's pidfd still reclaims."""
    pid_file = tmp_path / "failed-parent.pid"
    real_open = os.pidfd_open
    handles: list[RunningCommand] = []

    def refusing_after_spawn(pid: int, *flags: int) -> int:
        """Refuse the parent's handle only once the descendant exists."""
        if flags:
            return int(real_open(pid, *flags))
        wait_for_pid_file(pid_file, seconds=10, context="failed parent")
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(os, "pidfd_open", refusing_after_spawn)
    with ExternalWatchdog(60.0, context="failed parent") as guard:
        watch = _make_watch(pid_file, guard, handles, "failed parent")

        async def run_case() -> None:
            """Fail the parent's registration after its descendant spawns."""
            with loop_task_exception_recorder() as loop_messages:
                with pytest.raises(
                    ExternalCleanupUnavailableError, match="cannot open"
                ):
                    await _start_launch(_launch_for(watch))
                descendant = wait_for_pid_file(
                    pid_file,
                    seconds=5,
                    context="failed parent",
                )
                assert _reclaim_marker(pid_file).exists(), (
                    "the parent must acknowledge the reclaim before it settles"
                )
                assert handles, "the direct child must have been recorded"
                parent = handles[0].pid
                assert parent is not None, "the child must report a PID"
                wait_for_process_death(parent)
                wait_for_process_death(descendant, context="failed parent reclaim")
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())


@pytest.mark.timeout(0)  # the external guard bounds this case
def test_cancelling_the_failed_start_reclaim_settles_the_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation during failed-start reclaim settles before it surfaces."""
    pid_file = tmp_path / "cancelled-failed-parent.pid"
    real_open = os.pidfd_open
    request_started = threading.Event()
    request_release = threading.Event()
    handles: list[RunningCommand] = []
    real_request = descendant_support._request_reclaim

    def refusing_after_spawn(pid: int, *flags: int) -> int:
        """Refuse the parent's handle only once the descendant exists."""
        if flags:
            return int(real_open(pid, *flags))
        wait_for_pid_file(pid_file, seconds=10, context="cancelled failed parent")
        raise OSError(errno.EMFILE, "too many open files")

    def blocking_request(target: Path) -> None:
        """Hold the reclaim request until the test releases it."""
        request_started.set()
        request_release.wait(timeout=10)
        real_request(target)

    monkeypatch.setattr(os, "pidfd_open", refusing_after_spawn)
    monkeypatch.setattr(descendant_support, "_request_reclaim", blocking_request)
    with ExternalWatchdog(60.0, context="cancelled failed parent") as guard:
        watch = _make_watch(pid_file, guard, handles, "cancelled failed parent")

        async def run_case() -> None:
            """Cancel the start task while the failed-start reclaim is held."""
            with loop_task_exception_recorder() as loop_messages:
                task = asyncio.create_task(_start_launch(_launch_for(watch)))
                try:
                    assert await asyncio.to_thread(request_started.wait, 10.0), (
                        "the failed-start reclaim must reach its request barrier"
                    )
                    assert handles, "the direct child must have been recorded"
                    parent = handles[0].pid
                    assert parent is not None, "the child must report a PID"
                    task.cancel()
                    await asyncio.sleep(0.1)
                    _assert_parent_survives(parent)
                finally:
                    request_release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                descendant = wait_for_pid_file(
                    pid_file,
                    seconds=5,
                    context="cancelled failed parent",
                )
                assert _reclaim_marker(pid_file).exists(), (
                    "the parent must confirm the reclaim before the handle settles"
                )
                assert handles[0].result is not None, (
                    "the started handle must be settled before cancellation surfaces"
                )
                wait_for_process_death(parent)
                wait_for_process_death(
                    descendant,
                    context="cancelled failed parent",
                )
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())
