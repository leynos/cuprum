"""A run whose group settlement fails still reconciles and releases transports.

Group settlement runs before the drain, because a surviving descendant holding
the inherited pipes would stop the drain reaching end-of-file. If that step
fails, the run's tasks and its byte transports must still be released, and the
group error must remain the error the caller sees.
"""

from __future__ import annotations

import asyncio
import typing as typ
from types import SimpleNamespace

import pytest

from cuprum._process_handle import coordinator

if typ.TYPE_CHECKING:
    from cuprum._process_handle.coordinator import _ReconcileHooks
    from cuprum._process_handle.tasks import _HandleRun
    from cuprum._subprocess_spawn import _SubprocessExecution
    from cuprum._subprocess_wait_types import (
        _DrainContext,
        _DrainPair,
        _RunTaskOwnership,
    )


def _fake_run() -> _HandleRun:
    """Return the minimal run shape the finalizer reads."""
    return typ.cast(
        "_HandleRun",
        SimpleNamespace(
            ownership=object(),
            execution=object(),
            process=SimpleNamespace(pid=1234),
        ),
    )


def _fake_execution() -> _SubprocessExecution:
    """Return an execution placeholder the patched context builder ignores."""
    return typ.cast("_SubprocessExecution", object())


def _fake_context() -> _DrainContext:
    """Return a drain-context placeholder the patched drain ignores."""
    return typ.cast("_DrainContext", object())


def _hooks_recording(
    calls: list[str],
    *,
    fail_after: bool = False,
) -> _ReconcileHooks:
    """Return hooks that record reconciliation and transport release."""

    async def after() -> None:
        """Record and optionally fail the transport release."""
        await asyncio.sleep(0)
        calls.append("released-transports")
        if fail_after:
            message = "transport release failed"
            raise RuntimeError(message)

    return coordinator._ReconcileHooks(after=after)


def test_a_group_failure_still_reconciles_and_releases_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The group error propagates only after tasks and transports are handled."""

    async def scenario() -> None:
        """Fail group settlement and record the cleanup that follows."""
        calls: list[str] = []

        async def fail_group(_run: _HandleRun) -> None:
            """Fail the group-settlement step under test."""
            await asyncio.sleep(0)
            message = "group settlement failed"
            raise RuntimeError(message)

        def fake_context(
            _execution: _SubprocessExecution,
            _tasks: _RunTaskOwnership,
            _pid: int | None,
            *,
            preserve: bool,
        ) -> _DrainContext:
            """Record the preserve flag and return a placeholder context."""
            calls.append(f"context:preserve={preserve}")
            return _fake_context()

        async def fake_reconcile(
            _tasks: _RunTaskOwnership,
            _context: _DrainContext,
        ) -> _DrainPair:
            """Record reconciliation and report an empty drain pair."""
            await asyncio.sleep(0)
            calls.append("reconciled")
            return typ.cast("_DrainPair", (None, None))

        monkeypatch.setattr(
            coordinator,
            "_settle_owned_group_before_draining",
            fail_group,
        )
        monkeypatch.setattr(coordinator, "_drain_context", fake_context)
        monkeypatch.setattr(coordinator, "_reconcile_run_tasks", fake_reconcile)
        with pytest.raises(RuntimeError, match="group settlement failed"):
            await coordinator._finalize_settled_run(
                _fake_run(),
                _fake_execution(),
                preserve=True,
                hooks=_hooks_recording(calls),
            )
        assert calls == [
            "context:preserve=False",
            "reconciled",
            "released-transports",
        ], f"the failed group must still reconcile and release, got {calls!r}"

    asyncio.run(scenario())


def test_a_cleanup_failure_is_attached_to_the_group_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure during cleanup is recorded as a note, not substituted."""

    async def scenario() -> None:
        """Fail both group settlement and transport release."""
        calls: list[str] = []

        async def fail_group(_run: _HandleRun) -> None:
            """Fail the group-settlement step under test."""
            await asyncio.sleep(0)
            message = "group settlement failed"
            raise RuntimeError(message)

        def fake_context(
            _execution: _SubprocessExecution,
            _tasks: _RunTaskOwnership,
            _pid: int | None,
            *,
            preserve: bool,
        ) -> _DrainContext:
            """Return a placeholder context without recording it."""
            return _fake_context()

        async def fake_reconcile(
            _tasks: _RunTaskOwnership,
            _context: _DrainContext,
        ) -> _DrainPair:
            """Report an empty drain pair."""
            await asyncio.sleep(0)
            return typ.cast("_DrainPair", (None, None))

        monkeypatch.setattr(
            coordinator,
            "_settle_owned_group_before_draining",
            fail_group,
        )
        monkeypatch.setattr(coordinator, "_drain_context", fake_context)
        monkeypatch.setattr(coordinator, "_reconcile_run_tasks", fake_reconcile)
        with pytest.raises(RuntimeError, match="group settlement failed") as raised:
            await coordinator._finalize_settled_run(
                _fake_run(),
                _fake_execution(),
                preserve=True,
                hooks=_hooks_recording(calls, fail_after=True),
            )
        notes = getattr(raised.value, "__notes__", [])
        assert any("transport release failed" in note for note in notes), (
            f"the cleanup failure must be attached to the group error, got {notes!r}"
        )
        assert calls == ["released-transports"], (
            f"the transport release must still run, got {calls!r}"
        )

    asyncio.run(scenario())
