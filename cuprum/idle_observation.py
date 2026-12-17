"""Observe parent-side silence without replacing a run's idle diagnostic.

``RunOutputOptions.idle_after`` enables the watchdog in ``cuprum._idle_heartbeat``.
It snapshots context-local registrations at launch. Each due tick reports
``elapsed_total`` and ``elapsed_idle`` before stderr delivery or the caller's
``RunOutputOptions.on_idle`` callback. A command carries its ``exec_id``. An
aggregate pipeline has no single execution ID, so its value is None.

The metrics and tracing adapters in ``cuprum.adapters.idle`` use this channel
independently of ``ExecPhase`` and ``MetricsHook``. A failing observer retires
for that run while other observers, diagnostics and the command continue.
"""

from __future__ import annotations

import asyncio
import collections.abc as cabc
import contextvars
import dataclasses as dc
import inspect
import logging
import typing as typ

from cuprum._fail_open_logging import _emit_record
from cuprum._scope_registration import _TokenTupleRegistration

if typ.TYPE_CHECKING:
    from cuprum.events import ExecId

_LOGGER = logging.getLogger("cuprum.idle")


@dc.dataclass(frozen=True, slots=True)
class IdleEvent:
    """One due heartbeat, before the parent attempts its notification.

    Attributes
    ----------
    elapsed_total : float
        Monotonic seconds since the watchdog was armed.
    elapsed_idle : float
        Seconds since the latest non-empty monitored read, or start.
    exec_id : ExecId | None
        The command's execution UUID. An aggregate pipeline has no single
        stage to which the absence of reads can be attributed.
    """

    elapsed_total: float
    elapsed_idle: float
    exec_id: ExecId | None

    @property
    def scope(self) -> typ.Literal["command", "pipeline"]:
        """The owner of the monitored streams."""
        return "pipeline" if self.exec_id is None else "command"


type IdleHook = cabc.Callable[[IdleEvent], None]
_hooks: contextvars.ContextVar[tuple[IdleHook, ...]] = contextvars.ContextVar(
    "cuprum_idle_hooks", default=()
)


class IdleRegistration(_TokenTupleRegistration[IdleHook]):
    """Restore the previous idle hooks on detach or context manager exit.

    Parameters
    ----------
    hook : IdleHook
        Synchronous observer added to the current context.

    Notes
    -----
    Detach in reverse registration order in the context that installed the
    hook. A running watchdog retains the snapshot it took at launch.
    """

    __slots__ = ()

    def __init__(self, hook: IdleHook) -> None:
        """Register one synchronous observer in this context.

        Parameters
        ----------
        hook : IdleHook
            Callable receiving one idle event and returning None.
        """
        super().__init__(_hooks, hook)


def observe_idle(hook: IdleHook) -> IdleRegistration:
    """Observe due heartbeats in runs launched within this context.

    Parameters
    ----------
    hook : IdleHook
        Prompt synchronous callback returning None. A failing callback is
        disabled for the remaining ticks of that run. Registration alone
        never enables a heartbeat.

    Returns
    -------
    IdleRegistration
        Detach in reverse order in the registering context. Each watchdog
        takes its own snapshot at launch.

    Examples
    --------
    Collect events for a command with heartbeat reporting enabled::

        events = []
        with observe_idle(events.append):
            command.run_sync(output=RunOutputOptions(idle_after=30))
    """
    return IdleRegistration(hook)


def _failure_category(error: BaseException) -> str:
    """Expose only standard exception names from a fixed vocabulary."""
    categories = (asyncio.CancelledError, OSError, RuntimeError, TypeError, ValueError)
    for category in categories:
        if issubclass(type(error), category):
            return category.__name__
    return "Exception"


def _deliver(hook: IdleHook, event: IdleEvent) -> bool:
    """Keep only well-behaved observers for the next tick."""
    # No await occurs inside this boundary. A synchronous observer raising
    # CancelledError must not cancel the driver. Keep traceback, return value
    # and exception text out of diagnostics, even if coroutine disposal fails.
    try:
        result = typ.cast("object", contextvars.copy_context().run(hook, event))
        if result is None:
            return True
        if inspect.iscoroutine(result):
            result.close()
    except (Exception, asyncio.CancelledError) as exc:  # ruff: ignore[blind-except] - isolate synchronous observer failures
        # A custom exception may have an arbitrary, sensitive class name.
        error_type = _failure_category(exc)
    else:
        error_type = "InvalidReturn"
    fields: dict[str, object] = {
        "cuprum_action": "idle_observer_disabled",
        "cuprum_scope": event.scope,
        "cuprum_error_type": error_type,
    }
    if event.exec_id is not None:
        fields["cuprum_exec_id"] = str(event.exec_id)
    _emit_record(
        _LOGGER,
        logging.WARNING,
        ("idle_observer_disabled", ()),
        extra=fields,
    )
    return False


@dc.dataclass(slots=True)
class _IdleObservers:
    """Keep a separate set of working registrations for each armed run."""

    exec_id: ExecId | None
    hooks: tuple[IdleHook, ...] = dc.field(default_factory=_hooks.get)

    def __call__(self, elapsed_total: float, elapsed_idle: float) -> None:
        """Publish the same immutable observation to each surviving hook."""
        if self.hooks:
            event = IdleEvent(elapsed_total, elapsed_idle, self.exec_id)
            self.hooks = tuple(hook for hook in self.hooks if _deliver(hook, event))


__all__ = ["IdleEvent", "IdleHook", "IdleRegistration", "observe_idle"]
