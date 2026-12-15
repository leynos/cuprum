"""The emitter and line faults, installed by the faults context manager.

``_FaultInstall`` replaces one seam for the duration of a ``with`` block and
restores it on exit, so a check can be shown to fail on a deliberately broken
tree. It carries the emitter-field, whole-factory, and line-rewrite faults; the
hook, drain, and callback faults are in
:mod:`tests.helpers.event_parity.hook_faults`, mixed in here.

Every fault counts how many times it was applied, so a test can require the
predicted number: a fault that never bit proves nothing, and one that bit more
often than predicted is not the fault the test believes it is.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from tests.helpers.event_parity.callback_faults import _CallbackFaults
from tests.helpers.event_parity.faults_support import (
    EmitterFactory,
    EmitterTransform,
    FaultCounter,
    Rewrite,
    _context_mode,
    _emit_event_wrapper,
    _emitter_factory,
    _emitter_module,
    _EmitterFault,
    _flip_capture,
    _is_mode_tag_governed,
)
from tests.helpers.event_parity.hook_faults import _HookFaults

if typ.TYPE_CHECKING:
    from cuprum._line_callbacks import _LineEmissionContext
    from cuprum._line_event_emitter import _LineEventEmitter
    from cuprum._pipeline_types import _StageObservation
    from cuprum.events import ExecEvent


class _FaultInstall(_CallbackFaults, _HookFaults):
    """Install one named fault at its seam for the duration of a block.

    Attributes
    ----------
    counter:
        How many times the fault was applied; readable after the block.

    """

    def __init__(self, name: str | None) -> None:
        """Record the fault to install."""
        self._name = name
        self.counter = FaultCounter(rule=name or "none")
        self._restores: list[tuple[object, str, object]] = []

    def __enter__(self) -> FaultCounter:
        """Install the fault and return its counter.

        Returns
        -------
        FaultCounter
            The counter the block reads to check how often the fault bit.

        Raises
        ------
        ValueError
            If ``name`` is not a fault this module defines.
        """
        if self._name is None:
            return self.counter
        installer = getattr(self, f"_install_{self._name}", None)
        if installer is None:
            msg = f"unknown fault: {self._name!r}"
            raise ValueError(msg)
        # A fault may patch more than one seam, and a later patch can raise
        # after an earlier one has landed -- resolving a module that a
        # historical tree spells differently, for instance. Without this
        # guard the block never starts, so ``__exit__`` never runs and the
        # earlier patch outlives the fault, corrupting every later cell.
        try:
            installer()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self.counter

    def __exit__(self, *_exc: object) -> None:
        """Restore every patched seam."""
        for module, attribute, original in reversed(self._restores):
            setattr(module, attribute, original)
        self._restores.clear()

    def _patch(self, module: object, attribute: str, value: object) -> None:
        """Replace one module attribute, remembering what to restore."""
        self._restores.append((module, attribute, getattr(module, attribute)))
        setattr(module, attribute, value)

    def _install_emitter_field(self, field: str, value: object) -> None:
        """Replace one field of every composed emitter."""
        self._install_emitter_transform(
            lambda emitter: dc.replace(emitter, **{field: value})
        )

    def _install_emitter_transform(self, transform: EmitterTransform) -> None:
        """Apply an arbitrary transform to every composed emitter."""
        module = _emitter_module()
        fault = _EmitterFault(self.counter, transform)
        fault.bind(_emitter_factory())
        self._patch(module, "_line_event_emitter", fault)

    def _install_emitter_factory(self, factory: EmitterFactory) -> None:
        """Install a factory that decides per call whether to break the emitter."""
        self._patch(_emitter_module(), "_line_event_emitter", factory)

    # Emitter-field faults ---------------------------------------------------

    def _install_cwd(self) -> None:
        """Replace every line event's ``cwd`` with ``None``."""
        self._install_emitter_field("cwd", None)

    def _install_env(self) -> None:
        """Replace every line event's ``env`` with ``None``."""
        self._install_emitter_field("env", None)

    def _install_program(self) -> None:
        """Replace every line event's ``program`` with a wrong programme."""
        self._install_emitter_field("program", "wrong-program")

    def _install_argv(self) -> None:
        """Replace every line event's ``argv`` with one missing the programme."""
        self._install_emitter_field("argv", ("wrong-program",))

    def _install_pid(self) -> None:
        """Replace every line event's ``pid`` with a pid no child had."""
        self._install_emitter_field("pid", -4242)

    def _install_exec_id(self) -> None:
        """Replace every line event's correlation token with a fresh one."""
        from cuprum.events import new_exec_id

        self._install_emitter_field("exec_id", new_exec_id())

    def _install_tags(self) -> None:
        """Invert the ``capture`` tag on every line event."""
        self._install_emitter_transform(_flip_capture)

    def _install_project(self) -> None:
        """Replace every line event's trusted project name."""
        self._install_emitter_field("project", "wrong-project")

    def _install_env_mode(self) -> None:
        """Clear every line event's environment-mode field."""
        self._install_emitter_field("env_mode", None)

    def _install_capture_mode(self) -> None:
        """Clear every line event's capture-mode field."""
        self._install_emitter_field("capture_mode", None)

    # Whole-factory faults ---------------------------------------------------

    def _install_stage_pids_swapped(self) -> None:
        """Give each stage the other stage's pid."""
        original = _emitter_factory()
        counter = self.counter
        seen: dict[int, int] = {}

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Return the emitter bound to the other stage's pid, once known."""
            emitter = original(observation, context)
            if emitter is None or context.pid is None:
                return emitter
            counter.record()
            seen[id(observation)] = context.pid
            other = next(
                (pid for key, pid in seen.items() if key != id(observation)),
                None,
            )
            return emitter if other is None else dc.replace(emitter, pid=other)

        self._install_emitter_factory(factory)

    def _install_clock_prepared(self) -> None:
        """Read the wall clock once at preparation and reuse that reading."""
        original = _emitter_factory()
        counter = self.counter

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Freeze one wall-clock reading at preparation for every line."""
            emitter = original(observation, context)
            if emitter is None:
                return None
            counter.record()
            frozen = observation.wall_clock()
            return dc.replace(emitter, wall_clock=lambda: frozen)

        self._install_emitter_factory(factory)

    def _install_clock_other(self) -> None:
        """Stamp each line from the run's monotonic clock, not its wall clock."""
        original = _emitter_factory()
        counter = self.counter

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Stamp each line from the run's monotonic clock instead."""
            emitter = original(observation, context)
            if emitter is None:
                return None
            counter.record()
            return dc.replace(emitter, wall_clock=observation.monotonic_clock)

        self._install_emitter_factory(factory)

    def _install_event_replayed(self) -> None:
        """Replay the first line's event object for every later line."""
        original = _emitter_factory()
        counter = self.counter
        first: dict[int, ExecEvent] = {}

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Replay the first line's event object for every later line."""
            emitter = original(observation, context)
            if emitter is None:
                return None

            def replay(event: ExecEvent) -> None:
                """Dispatch the first line's event again, whatever came in."""
                counter.record()
                key = id(observation)
                emitter.emit_event(first.setdefault(key, event))

            return dc.replace(emitter, emit_event=replay)

        self._install_emitter_factory(factory)

    def _install_no_emission_with_callback(self) -> None:
        """Emit no line event when a caller ``on_line`` is also set."""
        original = _emitter_factory()
        counter = self.counter

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Return ``None`` when a caller callback is set, emitting nothing."""
            if context.on_line is not None:
                counter.record()
                return None
            return original(observation, context)

        self._install_emitter_factory(factory)

    def _install_no_emission_when_capture_off(self) -> None:
        """Emit no line event when the run does not capture."""
        self._install_conditional_silence("capture", fires_when=False)

    def _install_no_emission_when_echo_on(self) -> None:
        """Emit no line event when the run echoes."""
        self._install_conditional_silence("echo", fires_when=True)

    def _install_conditional_silence(self, tag: str, *, fires_when: bool) -> None:
        """Silence line emission whenever a mode tag has the given value."""
        original = _emitter_factory()
        counter = self.counter

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Return ``None`` when the mode tag has the fault's value."""
            governed = _is_mode_tag_governed(observation)
            if governed and _context_mode(observation, tag) is fires_when:
                counter.record()
                return None
            return original(observation, context)

        self._install_emitter_factory(factory)

    def _install_extra_clock_read(self) -> None:
        """Take two wall-clock readings per stage, where T4 allows one."""
        original = _emitter_factory()
        counter = self.counter
        strayed: set[int] = set()

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Take one more reading for the first stream composed for a stage."""
            if id(observation) not in strayed:
                strayed.add(id(observation))
                observation.wall_clock()
                counter.record()
            return original(observation, context)

        self._install_emitter_factory(factory)

    # Line-level faults ------------------------------------------------------

    def _install_line_altered(self) -> None:
        """Dispatch every line upper-cased, so its text no longer matches."""
        self._install_rewrite(
            lambda event: (dc.replace(event, line=event.line.upper()),)
        )

    def _install_line_dropped(self) -> None:
        """Drop every line event, dispatching nothing for a line."""
        self._install_rewrite(lambda _event: ())

    def _install_line_duplicated(self) -> None:
        """Dispatch each line's event twice."""
        self._install_rewrite(lambda event: (event, event))

    def _install_line_swapped(self) -> None:
        """Swap the order of adjacent line events by buffering one."""
        pending: list[ExecEvent] = []

        def swap(event: ExecEvent) -> tuple[ExecEvent, ...]:
            """Buffer one line event and emit each arriving pair reversed."""
            pending.append(event)
            if len(pending) < _SWAP_PAIR:
                return ()
            first, second = pending
            pending.clear()
            return (second, first)

        self._install_rewrite(swap)

    def _install_cr_kept(self) -> None:
        r"""Keep a trailing ``\r`` on a CRLF line, as a terminator bug would."""
        self._install_rewrite(
            lambda event: (
                dc.replace(event, line=event.line + "\r")
                if event.line in {"crlf-line", "second-crlf"}
                else event,
            )
        )

    def _install_rewrite(self, rewrite: Rewrite) -> None:
        """Wrap the emitter with a rewrite, counting each application."""
        original = _emitter_factory()
        counter = self.counter

        def factory(
            observation: _StageObservation,
            context: _LineEmissionContext,
        ) -> _LineEventEmitter | None:
            """Return the real emitter with its dispatcher rewritten."""
            emitter = original(observation, context)
            if emitter is None:
                return None
            return dc.replace(
                emitter,
                emit_event=_emit_event_wrapper(counter, observation, rewrite),
            )

        self._install_emitter_factory(factory)


# Two buffered events are what a swap needs before it can emit a pair.
_SWAP_PAIR = 2


def installed(name: str | None) -> _FaultInstall:
    """Return a context manager installing one named fault at its seam.

    Parameters
    ----------
    name:
        The fault to install, or ``None`` to install nothing.

    Returns
    -------
    _FaultInstall
        A context manager whose ``counter`` reports how often the fault bit.
    """
    return _FaultInstall(name)


__all__ = ["FaultCounter", "installed"]
