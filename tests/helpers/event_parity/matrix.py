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


_MODES = tuple(
    OutputMode(capture=capture, echo=echo, line_callback=callback)
    for capture in (False, True)
    for echo in (False, True)
    for callback in (False, True)
)

_CORE_SUBJECTS = (Subject.COMMAND, Subject.PIPELINE, Subject.LINES)
_CORE_HOOKS = tuple(HookKind)

MATRIX: tuple[Cell, ...] = tuple(
    Cell(subject=subject, hook=hook, mode=mode)
    for subject in _CORE_SUBJECTS
    for hook in _CORE_HOOKS
    for mode in _MODES
)

# D12 byte-mode items: `on_line` is refused in byte mode, so capture and echo
# are the only axes, and at least one must be on or no stream is read at all.
# Each hook kind is crossed with capture only, echo only, and both: twelve
# items. The silent combination is not a byte item because no line event exists
# there, which the silent command cells already cover.
_BYTE_MODES = tuple(
    OutputMode(capture=capture, echo=echo, line_callback=False)
    for capture in (False, True)
    for echo in (False, True)
    if capture or echo
)

_BYTES_ITEMS: tuple[Cell, ...] = tuple(
    Cell(subject=Subject.BYTES, hook=hook, mode=mode)
    for hook in _CORE_HOOKS
    for mode in _BYTE_MODES
)

# D12 concurrent items: one per hook kind. Two commands run under shared hooks,
# with capture, echo, and no caller callback.
_CONCURRENT_MODE = OutputMode(capture=True, echo=True, line_callback=False)

_CONCURRENT_ITEMS: tuple[Cell, ...] = tuple(
    Cell(subject=Subject.CONCURRENT, hook=hook, mode=_CONCURRENT_MODE)
    for hook in _CORE_HOOKS
)

D12_ITEMS: tuple[Cell, ...] = _BYTES_ITEMS + _CONCURRENT_ITEMS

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
