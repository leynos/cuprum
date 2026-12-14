"""The types a cell run produces and records: witnesses, journal, and run.

These are imported by the runner, its hooks and support modules, and the
checks, so they live on their own to keep the import graph acyclic and every
module within the file-size ceiling.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from cuprum.events import ExecEvent
    from cuprum.lines import LineEvent
    from cuprum.sh import BytesCommandResult, CommandResult
    from tests.helpers.event_parity import matrix
    from tests.helpers.event_parity.runner_hooks import _DispatchShape


@dc.dataclass(frozen=True, slots=True)
class StageWitness:
    """What one child recorded about itself.

    Attributes
    ----------
    pid:
        The child's own process identifier.
    cwd:
        The directory the child ran in, as the child saw it.
    parity:
        The value of ``PARITY`` in the child's environment, or ``None``.
    saw_peer:
        Whether a concurrent child observed its peer's witness before writing.

    """

    pid: int
    cwd: str
    parity: str | None
    saw_peer: bool = False


@dc.dataclass(slots=True)
class _Journal:
    """A run's journal of hook and callback calls, plus both deliveries.

    Bundling them together keeps the hook builders' signatures small and states
    that they are one record: the order the synchronous calls ran in, the lines
    the caller's callback received, and — for a ``lines()`` cell — the lines the
    iterator itself yielded. The iterator's deliveries are the only record of
    what that subject produced, so discarding them would leave its cells
    unwitnessed.
    """

    entries: list[JournalEntry] = dc.field(default_factory=list)
    callback_lines: list[LineEvent] = dc.field(default_factory=list)
    iterated_lines: list[LineEvent] = dc.field(default_factory=list)

    def record_hook(self, event: ExecEvent) -> None:
        """Record one synchronous hook's line delivery."""
        if event.line is not None and event.phase in {"stdout", "stderr"}:
            self.entries.append(
                JournalEntry(source="hook", stream=str(event.phase), text=event.line)
            )

    def record_callback(self, event: LineEvent) -> None:
        """Record one callback delivery, retaining the delivered line."""
        self.callback_lines.append(event)
        self.entries.append(
            JournalEntry(source="callback", stream=str(event.stream), text=event.text)
        )


@dc.dataclass(frozen=True, slots=True)
class JournalEntry:
    """One synchronous hook or callback invocation, in the order it ran.

    Attributes
    ----------
    source:
        ``hook`` for the observe hook, ``callback`` for the caller's ``on_line``.
    stream:
        The stream the line arrived on.
    text:
        The line text delivered.

    """

    source: str
    stream: str
    text: str


@dc.dataclass(frozen=True, slots=True)
class CellRun:
    """Everything one cell produced, for the checks to judge.

    Attributes
    ----------
    cell:
        The cell that ran.
    workdir:
        The working directory the children ran in.
    events_by_hook:
        Each hook's recorded events, keyed by hook name, in delivery order.
    journal:
        Synchronous hook and callback calls, in the order they ran.
    clock_readings:
        Every wall-clock reading the injected clock produced, in order.
    callback_lines:
        Every ``LineEvent`` the caller's ``on_line`` received, in order.
    iterated_lines:
        Every ``LineEvent`` the ``lines()`` iterator yielded, in order. Empty
        for every other subject.
    echoed:
        The stdout and stderr text the echo sinks received.
    started_at:
        The result's own wall-clock start, one per stage.
    captured:
        The stdout and stderr text each stage captured, per stage.
    captured_raw:
        The same capture as raw bytes, per stage. A byte-mode cell is compared
        here rather than through ``captured``, because decoding a byte run with
        ``errors="replace"`` maps every undecodable byte to one replacement
        character, so two different invalid bytes would compare equal.
    witnesses:
        One witness per stage that wrote one.
    results:
        The public result of each stage's run, or ``None`` when the subject
        does not return one.
    expectation:
        The literals the cell's run is judged against.
    dispatch:
        The shape each awaitable result reached the dispatcher as, in order.
        Empty for a cell with no awaitable hook.
    """

    cell: matrix.Cell
    workdir: pathlib.Path
    events_by_hook: cabc.Mapping[str, tuple[ExecEvent, ...]]
    journal: tuple[JournalEntry, ...]
    clock_readings: tuple[float, ...]
    callback_lines: tuple[LineEvent, ...]
    iterated_lines: tuple[LineEvent, ...]
    echoed: tuple[str, str]
    started_at: tuple[float, ...]
    captured: tuple[tuple[str | None, str | None], ...]
    witnesses: tuple[StageWitness, ...]
    results: tuple[CommandResult | BytesCommandResult | None, ...]
    expectation: typ.Any
    dispatch: tuple[_DispatchShape, ...] = ()
    captured_raw: tuple[tuple[bytes | None, bytes | None], ...] = ()
