"""Fail-open diagnostics when cleanup settlement fails after a run.

The settlement warning accompanies a run outcome that has already been
decided. A logging handler failure must not replace that outcome, while the
warning itself must still reach a working handler and a cancellation must
never be swallowed.
"""

from __future__ import annotations

import asyncio
import logging
import types
import typing as typ

import pytest

from cuprum import _subprocess_execution
from cuprum._subprocess_execution import _settle_after_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution


def _failing_settlement(
    error: BaseException,
) -> cabc.Callable[[object, object], cabc.Coroutine[object, object, None]]:
    """Return a watchdog-settlement double that raises *error*."""

    async def settle(_process: object, _execution: object) -> None:
        """Yield once, then fail the settlement."""
        await asyncio.sleep(0)
        raise error

    return settle


def test_settlement_warning_reaches_a_working_handler(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A settlement failure is reported once with the run's pid."""
    monkeypatch.setattr(
        _subprocess_execution,
        "_settle_run_watchdogs",
        _failing_settlement(RuntimeError("settlement failed")),
    )
    process = types.SimpleNamespace(pid=4242)
    execution = typ.cast("_SubprocessExecution", types.SimpleNamespace(idle=None))

    with caplog.at_level(
        logging.WARNING,
        logger="cuprum._subprocess_execution",
    ):
        asyncio.run(
            _settle_after_run(
                typ.cast("asyncio.subprocess.Process", process),
                execution,
            )
        )

    assert "cuprum.cleanup_settlement_failed pid=4242" in caplog.text, (
        f"the settlement failure must be logged; got {caplog.messages!r}"
    )


def test_a_logging_failure_does_not_replace_the_run_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler that raises cannot escape the settlement's fallback log."""
    monkeypatch.setattr(
        _subprocess_execution,
        "_settle_run_watchdogs",
        _failing_settlement(RuntimeError("settlement failed")),
    )

    def broken_log(*_args: object, **_kwargs: object) -> None:
        """Raise as a misconfigured handler would."""
        msg = "handler failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(_subprocess_execution._LOGGER, "log", broken_log)
    process = types.SimpleNamespace(pid=4242)
    execution = typ.cast("_SubprocessExecution", types.SimpleNamespace(idle=None))

    asyncio.run(
        _settle_after_run(
            typ.cast("asyncio.subprocess.Process", process),
            execution,
        )
    )


def test_settlement_cancellation_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation from the settlement still propagates to the caller."""
    monkeypatch.setattr(
        _subprocess_execution,
        "_settle_run_watchdogs",
        _failing_settlement(asyncio.CancelledError()),
    )
    process = types.SimpleNamespace(pid=4242)
    execution = typ.cast("_SubprocessExecution", types.SimpleNamespace(idle=None))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            _settle_after_run(
                typ.cast("asyncio.subprocess.Process", process),
                execution,
            )
        )
