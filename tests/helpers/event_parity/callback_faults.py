"""The caller-callback fault installers.

Split from :mod:`tests.helpers.event_parity.hook_faults` when that module passed
the repository's 400-line limit. Every fault here replaces the seam that
composes the caller's ``on_line`` into the drain's callback, so they share one
concern: what the caller's callback receives, and whether its result is used.

Mixed into the faults context manager, which supplies ``counter`` and
``_patch``.
"""

from __future__ import annotations

import inspect
import typing as typ

from cuprum import _line_callbacks
from tests.helpers.event_parity.faults_support import (
    FaultCounter,
    _call_on_line,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._line_callbacks import _LineEmissionContext, _LineHookOutcome
    from cuprum._pipeline_types import _StageObservation


class _CallbackFaults:
    """The callback-composition fault installers."""

    counter: FaultCounter

    def _patch(self, module: object, attribute: str, value: object) -> None:
        """Replace one module attribute; supplied by the context manager."""
        raise NotImplementedError

    def _install_callback_before_hook(self) -> None:
        """Call the caller's ``on_line`` before the observe hook, not after."""
        original = _line_callbacks._compose_line_callbacks
        counter = self.counter

        def reordered(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> cabc.Callable[[str], _LineHookOutcome] | None:
            """Return a callback that runs ``on_line`` before the emitter."""
            callback = original(observation, context)
            if callback is None or context.on_line is None:
                return callback
            on_line = context.on_line
            emitter = _line_callbacks._line_event_emitter(observation, context)

            def emit_callback_first(line: str) -> _LineHookOutcome:
                """Deliver the line to the callback, then to the observe hook."""
                counter.record()
                outcome = _call_on_line(on_line, line, context)
                if emitter is not None:
                    emitter.emit_line(line)
                return outcome

            return emit_callback_first

        self._patch(_line_callbacks, "_compose_line_callbacks", reordered)

    def _install_callback_awaitable_discarded(self) -> None:
        """Drop the awaitable the caller's callback returns.

        A callback that records its delivery after a suspension point is only
        witnessed if something awaits the coroutine it returns. Returning
        ``None`` in its place is the defect the delivery comparison exists to
        catch: the line reached the callback, so nothing but the awaitable
        distinguishes this from a correct run.
        """
        original = _line_callbacks._compose_line_callbacks
        counter = self.counter

        def discarding(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> cabc.Callable[[str], _LineHookOutcome] | None:
            """Return a callback that discards its ``on_line`` result."""
            callback = original(observation, context)
            if callback is None or context.on_line is None:
                return callback

            def drop_awaitable(line: str) -> _LineHookOutcome:
                """Deliver the line, discarding whatever the callback returned."""
                counter.record()
                outcome = callback(line)
                # The fault is the discarded awaitable: close it, and hand the
                # drain the callback's own non-awaitable result instead of the
                # coroutine, so nothing is ever scheduled for it.
                if inspect.iscoroutine(outcome):
                    outcome.close()
                    return None
                return outcome

            return drop_awaitable

        self._patch(_line_callbacks, "_compose_line_callbacks", discarding)


__all__ = ["_CallbackFaults"]
