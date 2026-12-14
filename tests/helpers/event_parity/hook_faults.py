"""Hook, drain, and callback faults, installed by the faults context manager.

These are split from :mod:`tests.helpers.event_parity.faults` because the
emitter faults and these together outgrow one module. The installers are
methods of a mixin the faults context manager inherits, so it still reaches
them as ``_install_<name>`` and needs no dispatch table.
"""

from __future__ import annotations

import typing as typ

from cuprum import _line_callbacks, _observability
from tests.helpers.event_parity.faults_support import (
    FaultCounter,
    _base_tags_import_sites,
    _call_on_line,
    _close,
    _drain_import_sites,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._line_callbacks import _LineEmissionContext, _LineHookOutcome
    from cuprum._pipeline_types import _StageObservation
    from cuprum.events import ExecHook
    from cuprum.sh import SafeCmd


class _HookFaults:
    """The hook, drain, and callback fault installers.

    Mixed into the faults context manager, which supplies ``counter`` and
    ``_patch``. Each method here replaces one hook-level seam.
    """

    counter: FaultCounter

    def _patch(self, module: object, attribute: str, value: object) -> None:
        """Replace one module attribute; supplied by the context manager."""
        raise NotImplementedError

    def _install_awaitable_dropped(self) -> None:
        """Drop and close every awaitable a hook returns."""
        counter = self.counter

        def dropping(
            hook: ExecHook,
            event: object,
            scheduled: list[object],
        ) -> None:
            """Drop and close whatever awaitable the hook returned."""
            result = hook(typ.cast("typ.Any", event))
            if result is not None:
                counter.record()
                _close(result)

        self._patch(_observability, "_emit_observe_hook", dropping)

    def _install_drain_skipped(self) -> None:
        """Replace the final hook drain with a no-op on every path."""

        async def no_op(_pending: list[object]) -> None:
            """Do nothing, so a parked hook's records never arrive."""

        self._patch(_observability, "_wait_for_exec_hook_tasks", no_op)
        for module in _drain_import_sites():
            self._patch(module, "_wait_for_exec_hook_tasks", no_op)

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

    def _install_tags_every_phase(self) -> None:
        """Invert ``capture`` on every phase, not only on line events."""
        original = _observability._base_stage_tags
        counter = self.counter

        def inverted(
            cmd: SafeCmd,
            *,
            capture: bool,
            echo_stdout: bool,
            echo_stderr: bool,
        ) -> dict[str, object]:
            """Build the tags with ``capture`` inverted."""
            counter.record()
            return original(
                cmd,
                capture=not capture,
                echo_stdout=echo_stdout,
                echo_stderr=echo_stderr,
            )

        self._patch(_observability, "_base_stage_tags", inverted)
        for module in _base_tags_import_sites():
            if hasattr(module, "_base_stage_tags"):
                self._patch(module, "_base_stage_tags", inverted)


__all__ = ["_HookFaults"]
