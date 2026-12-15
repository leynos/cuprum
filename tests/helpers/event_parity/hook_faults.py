"""Hook, drain, and callback faults, installed by the faults context manager.

These are split from :mod:`tests.helpers.event_parity.faults` because the
emitter faults and these together outgrow one module. The installers are
methods of a mixin the faults context manager inherits, so it still reaches
them as ``_install_<name>`` and needs no dispatch table.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import inspect
import typing as typ

from cuprum import _line_callbacks, _observability
from cuprum.lines import LineEvent
from tests.helpers.event_parity.faults_support import (
    FaultCounter,
    _base_tags_import_sites,
    _call_on_line,
    _close,
    _drain_import_sites,
    _echo_import_sites,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._capture_decode import _DecodeSettings
    from cuprum._line_callbacks import _LineEmissionContext, _LineHookOutcome
    from cuprum._line_stream.line_queue import _LineQueueItem
    from cuprum._line_stream.telemetry import _LineStreamTelemetry
    from cuprum._pipeline_types import _StageObservation
    from cuprum.events import ExecEvent, ExecHook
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
        """Replace the final hook drain with a no-op on every path.

        The replacement records each call, so the test can assert that a run
        reached the drain exactly as often as it should have. Without that
        count, the fault would be indistinguishable from a run that never
        reached its finalization at all.
        """
        counter = self.counter

        async def no_op(_pending: list[object]) -> None:
            """Record the call, then do no waiting at all.

            The function is ``async`` because the seam it replaces is awaited,
            and it yields one turn rather than returning ``None`` so it stays a
            genuine coroutine. It never awaits the pending hook tasks, which is
            the defect: a parked hook's records are lost.
            """
            counter.record()
            await asyncio.sleep(0)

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

    def _install_line_at_decreasing(self) -> None:
        """Stamp a later line of a stream earlier than the one before it (T5).

        The caller's ``on_line`` is called with a stamp that steps backwards
        within one (stage, stream), which is what a stamp taken from the wrong
        reference or a reused reading looks like. The observe-hook path runs
        through the real composed callback with ``on_line`` suppressed, so the
        hook's events stay correct and only ``LineEvent.at`` changes.
        """
        original = _line_callbacks._compose_line_callbacks
        counter = self.counter
        sequence: dict[tuple[int, str], int] = {}

        def compose(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> cabc.Callable[[str], _LineHookOutcome] | None:
            """Wrap the composed callback so a stream's stamps step backwards."""
            on_line = context.on_line
            emitter_callback = original(observation, dc.replace(context, on_line=None))
            if emitter_callback is None or on_line is None:
                return emitter_callback

            def stamp_then_deliver(line: str) -> _LineHookOutcome:
                """Deliver the line to the hook, then stamp it downwards."""
                emitter_callback(line)
                key = (id(observation), str(context.stream))
                index = sequence.get(key, 0)
                sequence[key] = index + 1
                counter.record()
                return on_line(
                    LineEvent(stream=context.stream, at=10.0 - index, text=line)
                )

            return stamp_then_deliver

        self._patch(_line_callbacks, "_compose_line_callbacks", compose)

    def _install_echo_dropped(self) -> None:
        """Suppress every echoed chunk, so an echo-on cell receives nothing."""
        counter = self.counter

        def drop(state: object, chunk: bytes) -> None:
            """Drop the chunk instead of mirroring it."""
            del state, chunk
            counter.record()

        # The module the echo call lives in moved between trees, so it is
        # resolved on the tree actually loaded rather than named here.
        for module in _echo_import_sites():
            self._patch(module, "_echo_chunk", drop)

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

    def _install_iterator_dropped(self) -> None:
        """Drop and close every delivery to the ``lines()`` iterator's sink."""
        self._install_iterator_sink_fault(drops_every_line=True)

    def _install_stamps_swapped(self) -> None:
        """Exchange a stage's ``start`` and ``exit`` timestamps.

        Both are lifecycle events, so T3 — which orders line phases only — is
        untouched, and the reading multiset is unchanged, so T1, T2, and T4 are
        all still satisfied. Only the association between an emission and the
        reading taken for it is violated, which is exactly what T6 compares and
        nothing else does.

        The observation's dispatcher is wrapped: it holds the stage's ``start``
        until the stage's ``exit`` arrives, then emits each with the other's
        timestamp. The events differ only in the reading they carry, so the
        swap is invisible to every rule that reads a field other than
        ``timestamp``.
        """
        from cuprum._pipeline_types import _StageObservation

        original = _StageObservation._emit_event
        counter = self.counter
        held: dict[int, ExecEvent] = {}

        def dispatch(self: _StageObservation, event: ExecEvent) -> None:
            """Hold ``start``, then emit it and ``exit`` with swapped stamps."""
            key = id(self)
            phase = str(event.phase)
            if phase == "start" and key not in held:
                held[key] = event
                return
            earlier = held.get(key)
            if phase != "exit" or earlier is None:
                original(self, event)
                return
            del held[key]
            counter.record()
            original(self, dc.replace(earlier, timestamp=event.timestamp))
            original(self, dc.replace(event, timestamp=earlier.timestamp))

        self._patch(_StageObservation, "_emit_event", dispatch)

    def _install_iterator_reordered(self) -> None:
        """Buffer one stdout delivery, so each later stdout line overtakes it."""
        self._install_iterator_sink_fault(drops_every_line=False)

    def _install_iterator_sink_fault(self, *, drops_every_line: bool) -> None:
        """Wrap the queue sink that feeds the ``lines()`` iterator.

        The sink is the seam between the drain and the iterator: every line the
        iterator can yield passes through it, so a fault here changes the
        iterator's own deliveries rather than any observe-hook event. Both the
        defining module and the importing spawn module are patched, because an
        eager ``from ... import _queue_line_sink`` binds its own reference.
        """
        from cuprum._line_stream import line_queue, spawn

        original = line_queue._queue_line_sink
        counter = self.counter
        state = _SinkFaultState()

        def factory(
            queue: asyncio.Queue[_LineQueueItem],
            telemetry: _LineStreamTelemetry | None = None,
            *,
            settlement_started: asyncio.Event | None = None,
        ) -> cabc.Callable[[LineEvent], cabc.Awaitable[None]]:
            """Return a sink that alters the deliveries before the queue sees them."""
            real = original(
                queue,
                telemetry,
                settlement_started=settlement_started,
            )

            async def sink(event: LineEvent) -> None:
                """Alter one delivery, counting each one that is altered."""
                counter.record()
                if drops_every_line:
                    return
                await state.reorder(event, real)

            return sink

        self._patch(line_queue, "_queue_line_sink", factory)
        self._patch(spawn, "_queue_line_sink", factory)

    def _install_bytes_byte_changed(self) -> None:
        """Change an invalid byte in a byte-mode capture to a different one.

        Every undecodable byte decodes to U+FFFD, so the *decoded* capture is
        unchanged and only the raw bytes differ. A check that compared the
        decoded text would pass; one that compares raw bytes must fail.

        The seam is ``_render``, which turns a byte-exact accumulator's raw
        buffer into the value the result carries. ``_capture_accumulators``
        binds the name when it imports it, so both the defining module and that
        module are patched.
        """
        from cuprum import _capture_accumulators, _capture_decode

        original = _capture_decode._render
        counter = self.counter

        def render(retained: bytes, settings: _DecodeSettings) -> str | bytes:
            """Return the rendered payload with one invalid byte changed."""
            payload = original(retained, settings)
            if isinstance(payload, bytes) and b"\xff" in payload:
                counter.record()
                return payload.replace(b"\xff", b"\xfe", 1)
            return payload

        self._patch(_capture_decode, "_render", render)
        if hasattr(_capture_accumulators, "_render"):
            self._patch(_capture_accumulators, "_render", render)


@dc.dataclass(slots=True)
class _SinkFaultState:
    """The one stdout delivery a reordering fault holds back, and whether it swapped.

    Attributes
    ----------
    held:
        The first stdout delivery, held until the next arrives.
    swapped:
        Whether the held delivery has already been released, so later deliveries
        pass through untouched.

    """

    held: LineEvent | None = None
    swapped: bool = False

    @staticmethod
    async def _deliver(
        real: cabc.Callable[[LineEvent], _LineHookOutcome],
        event: LineEvent,
    ) -> None:
        """Pass one event to the real sink, awaiting it only when it is a coroutine."""
        outcome = real(event)
        if outcome is not None:
            await outcome

    async def reorder(
        self,
        event: LineEvent,
        real: cabc.Callable[[LineEvent], _LineHookOutcome],
    ) -> None:
        """Swap the first two stdout deliveries, passing the rest through.

        The swap reorders the stdout stream without losing a line, so the
        iterator witness must catch it by ordering rather than by the missing
        line a drop would leave. A ``stderr`` delivery is never held, so the
        two streams' interleaving is untouched — only stdout's own order
        changes, which is exactly the order the witness checks per stream.
        """
        if event.stream != "stdout" or self.swapped:
            await self._deliver(real, event)
            return
        if self.held is None:
            self.held = event
            return
        first = self.held
        self.held = None
        self.swapped = True
        await self._deliver(real, event)
        await self._deliver(real, first)


__all__ = ["_HookFaults"]
