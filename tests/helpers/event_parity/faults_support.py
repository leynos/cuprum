"""Shared plumbing for the event-parity seeded faults.

The fault installers split across :mod:`tests.helpers.event_parity.faults` (the
emitter and line faults) and :mod:`tests.helpers.event_parity.hook_faults` (the
hook, drain, and callback faults). Both need the same counter, the same
emitter-factory wrapper, the same module lookups, and the same seam types, so
they live here.

Three rules are load-bearing. A fault that wraps a coroutine closes what it
drops, so no ``never awaited`` warning masks the result. A fault that patches a
module global patches the *defining* module, not a re-exporting one. And a
wrapper that returns ``None`` because production did must not count as an
application.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum import _line_callbacks
from cuprum.events import ExecEvent
from tests.helpers.event_parity import workload

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._line_callbacks import _LineEmissionContext, _LineHookOutcome
    from cuprum._line_event_emitter import _LineEventEmitter
    from cuprum._pipeline_types import _StageObservation
    from cuprum.lines import LineEvent

# The seam factory's real signature: it takes the observation and the emission
# context and returns an emitter, or ``None`` when nothing observes the stream.
type EmitterFactory = cabc.Callable[
    [_StageObservation, _LineEmissionContext], _LineEventEmitter | None
]
# A rewrite maps one line's event to the events actually dispatched for it: one
# rewritten event, several (duplication), or none (dropping).
type Rewrite = cabc.Callable[[ExecEvent], cabc.Sequence[ExecEvent]]
# The emitter transform a fault applies to each composed emitter.
type EmitterTransform = cabc.Callable[[_LineEventEmitter], _LineEventEmitter]


@dc.dataclass(slots=True)
class FaultCounter:
    """How many times one fault was applied.

    Attributes
    ----------
    rule:
        The fault's name.
    applied:
        How many times the fault replaced a value.

    """

    rule: str
    applied: int = 0

    def record(self) -> None:
        """Count one application."""
        self.applied += 1


class _EmitterFault:
    """Wrap the observation's emitter factory and alter the emitter it builds.

    The wrapper returns a ``dataclasses.replace`` of the real emitter, so it is
    the production emitter that emits and only the named change differs. It
    counts each application, which is once per composed stream, and does not
    count a stream for which production itself returned ``None``.
    """

    def __init__(
        self,
        counter: FaultCounter,
        transform: EmitterTransform,
    ) -> None:
        """Bind the counter and the emitter transform."""
        self._counter = counter
        self._transform = transform
        self._original: EmitterFactory = _missing_factory

    def bind(self, original: EmitterFactory) -> None:
        """Record the factory this fault wraps."""
        self._original = original

    def __call__(
        self,
        observation: _StageObservation,
        context: _LineEmissionContext,
    ) -> _LineEventEmitter | None:
        """Return the real emitter with the fault's change applied."""
        emitter = self._original(observation, context)
        if emitter is None:
            return None
        self._counter.record()
        return self._transform(emitter)


def _missing_factory(
    _observation: _StageObservation,
    _context: _LineEmissionContext,
) -> _LineEventEmitter | None:
    """Stand in until a fault binds the factory it wraps."""
    msg = "the emitter fault was used before its factory was bound"
    raise RuntimeError(msg)


def _emitter_factory() -> EmitterFactory:
    """Return the tree's emitter factory through a typed read.

    Returns
    -------
    EmitterFactory
        The factory the emitter faults wrap.
    """
    # The factory lives on whichever module defines it; ty cannot see the
    # attribute on a bare module object, so the read is scoped-ignored.
    factory = _emitter_module()._line_event_emitter  # ty: ignore[unresolved-attribute]
    return typ.cast("EmitterFactory", factory)


def _emitter_module() -> object:
    """Return the module that defines the emitter factory on this tree.

    Returns
    -------
    object
        The module holding ``_line_event_emitter``; access is by attribute.

    Raises
    ------
    LookupError
        If this tree has no per-stream emitter, so emitter faults cannot apply.
    """
    if hasattr(_line_callbacks, "_line_event_emitter"):
        return _line_callbacks
    msg = "this tree has no per-stream emitter, so emitter faults do not apply"
    raise LookupError(msg)


def _is_mode_tag_governed(observation: _StageObservation) -> bool:
    """Whether the observation's mode tags describe what its caller asked for.

    A command's and a pipeline stage's tags record the caller's own ``capture``
    and ``echo``. ``SafeCmd.lines()`` always consumes stdout through its own
    sink, so its ``capture`` tag is not what decides whether a line event
    exists. The fault, which is about a mode silencing a stream that should be
    read, therefore targets the command and pipeline cells only.

    Returns
    -------
    bool
        ``True`` when the mode tags govern this observation.
    """
    return not bool(observation.tags.get(workload.LINES_TAG, False))


def _context_mode(observation: _StageObservation, tag: str) -> bool:
    """Return one boolean mode tag off the observation's tags.

    Returns
    -------
    bool
        The tag's value, or ``False`` when absent.
    """
    return bool(observation.tags.get(tag, False))


def _drain_import_sites() -> tuple[object, ...]:
    """Return the modules that import the drain by name on this tree.

    A module that imports a name eagerly holds its own reference, so patching
    only the defining module would leave these callers calling the real drain.

    Returns
    -------
    tuple[object, ...]
        The finalization modules that reach the drain, on this tree.
    """
    # Imported here, not at module scope: the two oldest historical trees have
    # no finalization modules, and this harness is imported there too. A module
    # that is absent simply does not appear among the sites.
    modules = tuple(
        module
        for name in (
            "cuprum._command_finalization",
            "cuprum._pipeline_finalize",
            "cuprum._line_stream_finalization",
        )
        if (module := _import_optional(name)) is not None
    )
    return tuple(
        module for module in modules if hasattr(module, "_wait_for_exec_hook_tasks")
    )


def _import_optional(name: str) -> object | None:
    """Import ``name`` if this tree has it, else return ``None``.

    Returns
    -------
    object | None
        The imported module, or ``None`` when it is absent on this tree.
    """
    import importlib

    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        return None


def _base_tags_import_sites() -> tuple[object, ...]:
    """Return modules that import ``_base_stage_tags`` by name on this tree.

    Returns
    -------
    tuple[object, ...]
        The builders that call the tag builder, on this tree.
    """
    from cuprum import _command_internals, _pipeline_observation

    return (_command_internals, _pipeline_observation)


def _echo_import_sites() -> tuple[object, ...]:
    """Return the modules that call ``_echo_chunk`` by name on this tree.

    The echo call moved between trees: at HEAD it is ``_stream_drain_loop``,
    and on the four historical trees it is ``_streams``. Patching only the
    defining module (``_stream_echo``) would leave the caller calling the real
    echo, because an eager ``from ... import _echo_chunk`` binds its own
    reference. The call site is therefore resolved on the tree actually loaded,
    the same way :func:`_drain_import_sites` resolves the drain.

    Returns
    -------
    tuple[object, ...]
        The modules that reach the echo call, on this tree.
    """
    # Imported here, not at module scope: ``cuprum._stream_drain_loop`` exists
    # only at HEAD, and this harness is imported against the historical trees
    # too, which have no such module.
    modules = tuple(
        module
        for name in ("cuprum._stream_drain_loop", "cuprum._streams")
        if (module := _import_optional(name)) is not None
    )
    return tuple(module for module in modules if hasattr(module, "_echo_chunk"))


def _close(result: object) -> None:
    """Close a dropped coroutine, so no warning masks the fault."""
    close = getattr(result, "close", None)
    if callable(close):
        close()


def _call_on_line(
    on_line: cabc.Callable[[LineEvent], _LineHookOutcome],
    line: str,
    context: _LineEmissionContext,
) -> _LineHookOutcome:
    """Stamp and deliver one line to the caller's ``on_line``.

    Returns
    -------
    _LineHookOutcome
        Whatever the caller's hook returned.
    """
    from cuprum.lines import LineEvent

    return on_line(
        LineEvent(
            stream=context.stream,
            at=max(0.0, context.monotonic_clock() - context.started_at),
            text=line,
        )
    )


def _emit_event_wrapper(
    counter: FaultCounter,
    observation: _StageObservation,
    rewrite: Rewrite,
) -> cabc.Callable[[ExecEvent], None]:
    """Wrap an observation's dispatcher, rewriting each line before dispatch.

    ``rewrite`` maps a line event to the events actually dispatched for it, so a
    fault can alter, duplicate, or drop it. The wrapper is installed on the
    *emitter*, which holds ``observation._emit_event``, so a line's event is
    rewritten before it reaches the hooks — the seam a line-altering fault needs
    and the emitter field faults cannot reach.

    Returns
    -------
    collections.abc.Callable[[ExecEvent], None]
        The dispatcher that rewrites each line event before dispatch.
    """
    real = observation._emit_event

    def wrapped(event: ExecEvent) -> None:
        """Dispatch a non-line event unchanged, and rewrite a line event."""
        if str(event.phase) not in {"stdout", "stderr"}:
            real(event)
            return
        counter.record()
        for dispatched in rewrite(event):
            real(dispatched)

    return wrapped


def _flip_capture(emitter: _LineEventEmitter) -> _LineEventEmitter:
    """Return the emitter with its ``capture`` tag inverted.

    Returns
    -------
    _LineEventEmitter
        A copy of the emitter whose ``capture`` tag is flipped.
    """
    flipped = dict(emitter.tags)
    flipped["capture"] = not bool(flipped.get("capture"))
    return dc.replace(emitter, tags=flipped)


__all__ = [
    "EmitterFactory",
    "EmitterTransform",
    "FaultCounter",
    "Rewrite",
    "_EmitterFault",
    "_base_tags_import_sites",
    "_call_on_line",
    "_close",
    "_context_mode",
    "_drain_import_sites",
    "_echo_import_sites",
    "_emit_event_wrapper",
    "_emitter_factory",
    "_emitter_module",
    "_flip_capture",
    "_is_mode_tag_governed",
]
