"""A failed start reclaims the child and releases its output transports.

The child is spawned before its start event and its stream tasks are attached.
A failure in either step leaves no handle to settle, so the startup reclaim is
the only route that can stop the child and close the parent's read pipes.
"""

from __future__ import annotations

import asyncio
import typing as typ
from types import SimpleNamespace

import pytest

from cuprum._process_handle import control, tasks
from cuprum._subprocess_startup_abandon import _release_output_transports

if typ.TYPE_CHECKING:
    import asyncio as asyncio_typing

    from cuprum._pipeline_types import _EventDetails
    from cuprum._subprocess_spawn import _SubprocessExecution


def _fake_process() -> asyncio.subprocess.Process:
    """Return the placeholder process the patched steps ignore."""
    return typ.cast("asyncio.subprocess.Process", object())


def _fake_execution() -> _SubprocessExecution:
    """Return the execution shape the reclaim reads."""
    return typ.cast(
        "_SubprocessExecution",
        SimpleNamespace(
            ctx=SimpleNamespace(cancel_grace=1.0),
            owns_process_group=False,
            observation=object(),
        ),
    )


def test_a_failed_start_releases_the_output_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reclaim terminates the child before releasing its pipes."""

    async def scenario() -> None:
        """Record the order of termination and transport release."""
        calls: list[str] = []

        async def fake_terminate(
            _process: asyncio_typing.subprocess.Process,
            _grace: float,
            *,
            owns_group: bool,
            observation: object,
        ) -> None:
            """Record the termination and its group-ownership policy."""
            await asyncio.sleep(0)
            calls.append(f"terminated:owns_group={owns_group}")

        async def fake_release(
            _process: asyncio_typing.subprocess.Process,
            _execution: _SubprocessExecution,
        ) -> None:
            """Record the transport release."""
            await asyncio.sleep(0)
            calls.append("released-transports")

        monkeypatch.setattr(control, "_terminate_shielded", fake_terminate)
        monkeypatch.setattr(
            "cuprum._subprocess_startup_abandon._release_output_transports",
            fake_release,
        )
        await tasks._reclaim_failed_start(
            _fake_process(),
            _fake_execution(),
            RuntimeError("startup failed"),
        )
        assert calls == [
            "terminated:owns_group=False",
            "released-transports",
        ], f"the reclaim must terminate, then release, got {calls!r}"

    asyncio.run(scenario())


def test_a_termination_failure_still_releases_the_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed stop is noted on the startup error and the pipes still close."""

    async def scenario() -> None:
        """Fail termination and record the release that follows."""
        calls: list[str] = []
        startup_error = RuntimeError("startup failed")

        async def failing_terminate(
            _process: asyncio_typing.subprocess.Process,
            _grace: float,
            *,
            owns_group: bool,
            observation: object,
        ) -> None:
            """Fail the termination step under test."""
            await asyncio.sleep(0)
            message = "termination failed"
            raise RuntimeError(message)

        async def fake_release(
            _process: asyncio_typing.subprocess.Process,
            _execution: _SubprocessExecution,
        ) -> None:
            """Record the transport release."""
            await asyncio.sleep(0)
            calls.append("released-transports")

        monkeypatch.setattr(control, "_terminate_shielded", failing_terminate)
        monkeypatch.setattr(
            "cuprum._subprocess_startup_abandon._release_output_transports",
            fake_release,
        )
        await tasks._reclaim_failed_start(
            _fake_process(),
            _fake_execution(),
            startup_error,
        )
        assert calls == ["released-transports"], (
            f"a failed stop must still release the pipes, got {calls!r}"
        )
        notes = getattr(startup_error, "__notes__", [])
        assert any("termination failed" in note for note in notes), (
            f"the stop failure must be noted on the startup error, got {notes!r}"
        )

    asyncio.run(scenario())


def test_cancellation_completes_the_reclaim_before_it_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled reclaim still releases the pipes before the cancellation."""

    async def scenario() -> None:
        """Cancel the reclaim while its stop is running."""
        calls: list[str] = []
        started = asyncio.Event()

        async def slow_terminate(
            _process: asyncio_typing.subprocess.Process,
            _grace: float,
            *,
            owns_group: bool,
            observation: object,
        ) -> None:
            """Hold the stop briefly so the cancellation lands inside it."""
            started.set()
            await asyncio.sleep(0.2)

        async def fake_release(
            _process: asyncio_typing.subprocess.Process,
            _execution: _SubprocessExecution,
        ) -> None:
            """Record the transport release."""
            await asyncio.sleep(0)
            calls.append("released-transports")

        monkeypatch.setattr(control, "_terminate_shielded", slow_terminate)
        monkeypatch.setattr(
            "cuprum._subprocess_startup_abandon._release_output_transports",
            fake_release,
        )
        reclaim = asyncio.create_task(
            tasks._reclaim_failed_start(
                _fake_process(),
                _fake_execution(),
                RuntimeError("startup failed"),
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        reclaim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reclaim
        assert calls == ["released-transports"], (
            f"a cancelled reclaim must still release the pipes, got {calls!r}"
        )

    asyncio.run(scenario())


def test_the_transport_release_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real release helper reports a close failure instead of raising."""

    async def scenario() -> None:
        """Release a fake process whose transport close raises."""
        reports: list[tuple[str, _EventDetails]] = []
        process = SimpleNamespace(
            pid=1234,
            stdout=SimpleNamespace(transport=SimpleNamespace(close=_failing_close)),
            stderr=None,
        )
        execution = typ.cast(
            "_SubprocessExecution",
            SimpleNamespace(
                observation=SimpleNamespace(
                    exec_id="test-exec",
                    emit=lambda name, details: reports.append((name, details)),
                ),
            ),
        )

        await _release_output_transports(
            typ.cast("asyncio.subprocess.Process", process),
            execution,
        )
        assert len(reports) == 1, f"expected one reclaim report, got {reports!r}"
        name, details = reports[0]
        assert name == "teardown_error", f"the report must be teardown_error: {name}"
        assert details.operation == "transport_close", (
            f"the report must name transport_close, got {details.operation!r}"
        )
        assert details.error_type == "RuntimeError", (
            f"the report must name the failure's type, got {details.error_type!r}"
        )

    asyncio.run(scenario())


def _failing_close() -> None:
    """Fail a transport close so the helper's handling is exercised."""
    message = "transport close failed"
    raise RuntimeError(message)
