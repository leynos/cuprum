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

from cuprum import RunOutputOptions
from cuprum.unittests import _supervised_descendants_support as support
from cuprum.unittests import _supervised_worker_ownership as ownership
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
    if mode == "signal":

        class _FailingOwner:
            """Refuse a cleanup signal through an otherwise retained owner."""

            def stop(self, _pid: int | None, **_kwargs: object) -> None:
                """Preserve the signalling error for the owning case."""
                msg = "signal denied"
                raise PermissionError(msg)

        monkeypatch.setattr(ownership, "_owner_for", lambda _path: _FailingOwner())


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
def test_direct_cleanup_rejects_missing_worker_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup: _CleanupCall,
) -> None:
    """Cleanup refuses a PID file without its retained worker capability."""
    pid_file = tmp_path / "worker.pid"
    pid_file.write_text("4242", encoding="utf-8")

    with pytest.raises(RuntimeError, match="no retained cleanup handle"):
        cleanup(pid_file, context="direct cleanup")


@support._linux_only
@pytest.mark.parametrize(
    "leader_mode",
    ["exit", "unterminated"],
    ids=["exit", "unterminated"],
)
def test_supervised_tree_rejects_eof_before_worker_readiness(
    tmp_path: Path,
    leader_mode: str,
) -> None:
    """A missing owner file closes the ack pipe and cannot look successful."""
    pid_file = tmp_path / f"missing-owner-{leader_mode}.pid"
    owner_file = pid_file.with_name(pid_file.name + ".owner")
    leader_file = pid_file.with_name(pid_file.name + ".leader")

    with support._reap_on_failure(
        pid_file,
        context=f"missing-owner {leader_mode} worker",
    ):
        owner_file.unlink()
        assert not owner_file.exists(), (
            "the child must encounter a missing owner discovery file before it "
            "can publish readiness"
        )
        result = asyncio.run(
            support.tree_command(pid_file, leader_mode).run(
                context=support.supervised_context(cancel_grace=0.2),
                output=RunOutputOptions(capture=True),
            )
        )

        assert leader_file.exists(), (
            "the leader must reach its readiness read after the worker fails"
        )
        assert not pid_file.exists(), (
            "a worker that cannot discover its owner must not publish readiness"
        )
        assert result.exit_code != 0, (
            "EOF before the worker acknowledgement must fail the leader; "
            f"got {result.exit_code!r} for {leader_mode}"
        )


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
