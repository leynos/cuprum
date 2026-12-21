"""The cell matrix: every combination the parity suite runs.

A *cell* is one (subject, hook kind, output mode) triple. The core matrix is
the full Cartesian product of four hook kinds, eight output modes, and three
subjects — 96 cells — beside which 16 specification-only items add byte mode
and overlapping concurrent runs (plan decision D12).

The full product is used rather than a covering array because it is cheap: one
real child per cell costs tens of milliseconds. There is therefore no argument
about which combinations matter enough to include.
"""

from __future__ import annotations

import dataclasses as dc
import enum
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class HookKind(enum.StrEnum):
    """Which observe-hook shapes a cell registers.

    The members follow the branches of ``_emit_observe_hook``: a synchronous
    hook returns ``None``; an ``async def`` returns a native coroutine; an
    object with ``__await__`` reaches the general ``inspect.isawaitable`` test;
    and a mixed cell registers one synchronous and one awaitable hook
    together, which is the only way the two shapes share a run.
    """

    SYNC = "sync"
    ASYNC = "async"
    AWAITABLE = "awaitable"
    MIXED = "mixed"


class Subject(enum.StrEnum):
    """What a cell executes.

    ``COMMAND`` is one ``SafeCmd``; ``PIPELINE`` is two stages, whose
    observations are built by a different path; ``LINES`` is
    ``SafeCmd.lines()``, which installs its own awaitable sink and has its own
    spawn and finalization path. ``BYTES`` and ``CONCURRENT`` exist only for the
    specification-only items.
    """

    COMMAND = "command"
    PIPELINE = "pipeline"
    LINES = "lines"
    BYTES = "bytes"
    CONCURRENT = "concurrent"


@dc.dataclass(frozen=True, slots=True)
class OutputMode:
    """Whether capture, echo, and a caller line callback are each on.

    Attributes
    ----------
    capture:
        Whether the run captures output into its result.
    echo:
        Whether output is mirrored to the context's sinks.
    line_callback:
        Whether the caller supplies ``RunOutputOptions.on_line``.

    """

    capture: bool
    echo: bool
    line_callback: bool

    @property
    def is_silent(self) -> bool:
        """Whether nothing consumes the streams, so no line event exists."""
        return not (self.capture or self.echo or self.line_callback)

    @property
    def mode_id(self) -> str:
        """The mode's spelling inside a cell identifier."""
        parts = [
            name
            for name, is_on in (
                ("capture", self.capture),
                ("echo", self.echo),
                ("callback", self.line_callback),
            )
            if is_on
        ]
        return "-".join(parts) if parts else "silent"


@dc.dataclass(frozen=True, slots=True)
class Cell:
    """One independently runnable combination.

    Attributes
    ----------
    subject:
        What the cell executes.
    hook:
        Which observe-hook shapes it registers.
    mode:
        Which output modes are on.

    """

    subject: Subject
    hook: HookKind
    mode: OutputMode

    @property
    def cell_id(self) -> str:
        """A stable, human-readable identifier for this cell."""
        return f"{self.subject}-{self.hook}-{self.mode.mode_id}"

    @property
    def is_byte_mode(self) -> bool:
        """Whether this is a byte-mode item, absent on the oldest trees."""
        return self.subject is Subject.BYTES

    @property
    def is_concurrent(self) -> bool:
        """Whether this is a concurrent-overlap item."""
        return self.subject is Subject.CONCURRENT

    @property
    def is_silent(self) -> bool:
        """Whether no stream is consumed, so no line event can exist."""
        if self.subject in {Subject.LINES, Subject.BYTES}:
            return False
        return self.mode.is_silent


_CORE_SUBJECTS = (Subject.COMMAND, Subject.PIPELINE, Subject.LINES)
_CORE_HOOKS = tuple(HookKind)


def _all_modes() -> tuple[OutputMode, ...]:
    """Return the eight output modes: capture, echo, and callback, each on or off."""
    return tuple(
        OutputMode(capture, echo, callback)
        for capture in (False, True)
        for echo in (False, True)
        for callback in (False, True)
    )


def build_matrix() -> tuple[Cell, ...]:
    """Return the full product of the three core subjects, hooks, and modes.

    Returns
    -------
    tuple[Cell, ...]
        The 96 core cells.
    """
    return tuple(
        Cell(subject, hook, mode)
        for subject in _CORE_SUBJECTS
        for hook in _CORE_HOOKS
        for mode in _all_modes()
    )


def _byte_modes() -> tuple[OutputMode, ...]:
    """Return the byte-mode items' modes: capture and echo, at least one on.

    ``on_line`` is refused in byte mode and a silent byte cell would read no
    stream, so the three modes are capture only, echo only, and both.

    Returns
    -------
    tuple[OutputMode, ...]
        The three byte-mode variants, each without a callback.
    """
    return tuple(
        OutputMode(capture=capture, echo=echo, line_callback=False)
        for capture in (False, True)
        for echo in (False, True)
        if capture or echo
    )


def build_d12_items() -> tuple[Cell, ...]:
    """Return the 16 specification-only items: byte mode and concurrent runs.

    Returns
    -------
    tuple[Cell, ...]
        Twelve byte-mode cells plus four concurrent cells, one per hook kind.
    """
    concurrent_mode = OutputMode(capture=True, echo=True, line_callback=False)
    byte_cells = tuple(
        Cell(Subject.BYTES, hook, mode)
        for hook in _CORE_HOOKS
        for mode in _byte_modes()
    )
    concurrent_cells = tuple(
        Cell(Subject.CONCURRENT, hook, concurrent_mode) for hook in _CORE_HOOKS
    )
    return byte_cells + concurrent_cells


MATRIX: tuple[Cell, ...] = build_matrix()
D12_ITEMS: tuple[Cell, ...] = build_d12_items()
ALL_ITEMS: tuple[Cell, ...] = MATRIX + D12_ITEMS


def _assert_unique(items: cabc.Sequence[Cell]) -> None:
    """Fail if any cell identifier repeats."""
    identifiers = [cell.cell_id for cell in items]
    if len(set(identifiers)) != len(identifiers):
        duplicates = sorted({
            name for name in identifiers if identifiers.count(name) > 1
        })
        msg = f"duplicate cell identifiers: {duplicates!r}"
        raise AssertionError(msg)


_assert_unique(ALL_ITEMS)

__all__ = [
    "ALL_ITEMS",
    "D12_ITEMS",
    "MATRIX",
    "Cell",
    "HookKind",
    "OutputMode",
    "Subject",
]
