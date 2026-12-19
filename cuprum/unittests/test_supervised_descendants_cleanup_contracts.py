"""Cleanup contracts for the supervised-descendant test helpers.

The shared helpers clean up sessioned workers from fallback contexts and
direct calls. These cases pin that explicit exit assertions skip on an
unobservable host, that malformed or unreadable PID files are reported rather
than treated as success, and that fallback cleanup never replaces an active
test failure while still reporting the cleanup error beside it.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import typing as typ

import pytest

from cuprum.unittests import _supervised_descendants_support as support
from tests.helpers.process_exit import ExitObservation

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    type _CleanupCall = cabc.Callable[..., object]
    type _WaitAssertion = cabc.Callable[..., cabc.Coroutine[typ.Any, typ.Any, None]]

_LOGGER = "cuprum.unittests._supervised_descendants_support"


def _configure_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
    pid_file: Path,
    mode: str,
) -> None:
    """Arrange one cleanup failure mode against *pid_file*."""
    if mode == "read":
        pid_file.mkdir()
        return
    pid_file.write_text(
        "not-a-pid" if mode == "parse" else "4242",
        encoding="utf-8",
    )
    if mode == "observe":
        monkeypatch.setattr(
            support,
            "observe_exit",
            lambda _pid: ExitObservation.UNOBSERVABLE,
        )
    elif mode == "signal":

        def refuse_signal(_pid: int, _signal: int) -> None:
            """Refuse the cleanup signal."""
            msg = "signal denied"
            raise PermissionError(msg)

        monkeypatch.setattr(
            support,
            "observe_exit",
            lambda _pid: ExitObservation.RUNNING,
        )
        monkeypatch.setattr(support.os, "kill", refuse_signal)


@pytest.mark.parametrize(
    ("attribute", "result", "helper"),
    [
        (
            "_observe_exit_within",
            lambda _pid, _seconds: ExitObservation.UNOBSERVABLE,
            support.wait_dead,
        ),
        ("_reaped_within", lambda _pid, _seconds: None, support.wait_reaped),
    ],
    ids=["wait_dead", "wait_reaped"],
)
def test_exit_assertions_skip_when_exit_is_unobservable(
    monkeypatch: pytest.MonkeyPatch,
    attribute: str,
    result: object,
    helper: _WaitAssertion,
) -> None:
    """An explicit exit assertion skips when the host cannot observe it."""
    monkeypatch.setattr(support, attribute, result)

    with pytest.raises(pytest.skip.Exception, match="cannot observe"):
        asyncio.run(helper(1234, context="unobservable worker"))


@pytest.mark.parametrize(
    ("contents", "message"),
    [("", "is empty"), ("   \n", "is empty"), ("not-a-pid", "is malformed")],
    ids=["empty", "blank", "malformed"],
)
@pytest.mark.parametrize(
    "cleanup",
    [support.kill_recorded_worker, support.os_kill_and_wait],
    ids=["kill_recorded_worker", "os_kill_and_wait"],
)
def test_direct_cleanup_rejects_empty_or_malformed_pid_files(
    tmp_path: Path,
    cleanup: _CleanupCall,
    contents: str,
    message: str,
) -> None:
    """Direct cleanup raises for an unusable PID file instead of succeeding."""
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text(contents, encoding="utf-8")

    with pytest.raises(RuntimeError, match=message):
        cleanup(pid_file, context="direct cleanup")


@pytest.mark.parametrize(
    "cleanup",
    [support.kill_recorded_worker, support.os_kill_and_wait],
    ids=["kill_recorded_worker", "os_kill_and_wait"],
)
def test_direct_cleanup_propagates_a_pid_file_read_failure(
    tmp_path: Path,
    cleanup: _CleanupCall,
) -> None:
    """A PID path that cannot be read surfaces its error, not success."""
    pid_file = tmp_path / "worker.pid"
    pid_file.mkdir()

    with pytest.raises(OSError, match=r"(?i)directory|denied"):
        cleanup(pid_file, context="direct cleanup")


@pytest.mark.parametrize(
    "cleanup",
    [support.kill_recorded_worker, support.os_kill_and_wait],
    ids=["kill_recorded_worker", "os_kill_and_wait"],
)
def test_direct_cleanup_reports_unobservable_worker_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup: _CleanupCall,
) -> None:
    """Cleanup raises when it cannot observe whether the worker is running."""
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("4242", encoding="utf-8")
    monkeypatch.setattr(
        support,
        "observe_exit",
        lambda _pid: ExitObservation.UNOBSERVABLE,
    )

    with pytest.raises(RuntimeError, match="cannot observe process 4242"):
        cleanup(pid_file, context="direct cleanup")


@pytest.mark.parametrize(
    "cleanup",
    [support.kill_recorded_worker, support.os_kill_and_wait],
    ids=["kill_recorded_worker", "os_kill_and_wait"],
)
def test_direct_cleanup_propagates_a_signal_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup: _CleanupCall,
) -> None:
    """A signal the cleanup cannot send is reported, not swallowed."""
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("4242", encoding="utf-8")
    _configure_cleanup_failure(monkeypatch, pid_file, "signal")

    with pytest.raises(PermissionError, match="signal denied"):
        cleanup(pid_file, context="direct cleanup")


def _fail_through_sync_context(
    pid_file: Path,
    context: str,
    active: AssertionError,
) -> None:
    """Raise *active* inside the sync fallback context."""
    with support._reap_on_failure(pid_file, context=context):
        raise active


async def _run_sync_failure(
    pid_file: Path,
    context: str,
    active: AssertionError,
) -> None:
    """Run the sync fallback failure inside an awaitable case."""
    await asyncio.sleep(0)
    _fail_through_sync_context(pid_file, context, active)


async def _fail_through_async_context(
    pid_file: Path,
    context: str,
    active: AssertionError,
) -> None:
    """Raise *active* inside the async fallback context."""
    async with support._reap_on_failure_async(pid_file, context=context):
        raise active


@dc.dataclass(frozen=True, slots=True)
class _FallbackCleanupCase:
    """One fallback variant and cleanup failure mode under test."""

    pid_file: Path
    runner: cabc.Callable[
        [Path, str, AssertionError], cabc.Coroutine[typ.Any, typ.Any, None]
    ]
    context: str


@pytest.fixture(
    params=[
        (name, runner, mode)
        for name, runner in (
            ("sync", _run_sync_failure),
            ("async", _fail_through_async_context),
        )
        for mode in ("read", "parse", "observe", "signal")
    ],
    ids=lambda case: f"{case[0]}-{case[2]}",
)
def fallback_cleanup_case(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _FallbackCleanupCase:
    """Arrange one fallback cleanup failure mode."""
    name, runner, mode = request.param
    pid_file = tmp_path / "worker.pid"
    _configure_cleanup_failure(monkeypatch, pid_file, mode)
    return _FallbackCleanupCase(
        pid_file=pid_file,
        runner=runner,
        context=f"{name} cleanup",
    )


def test_fallback_preserves_an_active_failure_when_cleanup_fails(
    caplog: pytest.LogCaptureFixture,
    fallback_cleanup_case: _FallbackCleanupCase,
) -> None:
    """Fallback cleanup reports its error beside the active test failure."""
    case = fallback_cleanup_case
    active = AssertionError("active test failure")

    with (
        caplog.at_level(logging.WARNING, logger=_LOGGER),
        pytest.raises(AssertionError, match="active test failure") as excinfo,
    ):
        asyncio.run(case.runner(case.pid_file, case.context, active))

    assert excinfo.value is active, "cleanup must preserve the active failure"
    assert any(
        f"cleanup failed for {case.context}" in note for note in active.__notes__
    ), (
        "the cleanup failure must be noted on the active error; got "
        f"{active.__notes__!r}"
    )
    expected_log = f"supervised worker cleanup failed context={case.context}"
    assert expected_log in caplog.text, (
        f"the cleanup failure must be logged; got {caplog.messages!r}"
    )


def test_sync_fallback_reports_cleanup_failure_after_a_successful_body(
    tmp_path: Path,
) -> None:
    """A cleanup failure is not hidden as success when the body passed."""
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("not-a-pid", encoding="utf-8")

    with (
        pytest.raises(RuntimeError, match="is malformed"),
        support._reap_on_failure(pid_file, context="successful sync body"),
    ):
        pass


def test_async_fallback_reports_cleanup_failure_after_a_successful_body(
    tmp_path: Path,
) -> None:
    """Async cleanup failure is not hidden as success when the body passed."""
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("", encoding="utf-8")

    async def run_case() -> None:
        """Complete a body successfully, then let cleanup fail."""
        async with support._reap_on_failure_async(
            pid_file,
            context="successful async body",
        ):
            pass

    with pytest.raises(RuntimeError, match="is empty"):
        asyncio.run(run_case())
