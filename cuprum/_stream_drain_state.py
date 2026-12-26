"""Per-drain echo bookkeeping shared by the stream consumers.

A drain of one subprocess stream owns three small pieces of mutable state:
the collector for categorical echo-failure and delivery-loss records that
becomes ``CommandResult.relay_fallbacks``, the guard that stops further echo
writes after the first handled synchronous sink failure, and the cursor
recording whether a mirrored sink is mid-line for the idle heartbeat. Bounded
delivery coalesces repeated loss records by stream and category while keeping
saturating internal occurrence and byte counters. Worker shutdown may append
deferred delivery failures and loss. The ``cuprum._streams`` module re-exports
these names.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._delivery_counters import _saturating_add

if typ.TYPE_CHECKING:
    from cuprum.echo_events import EchoErrorCategory, EchoStream, RelayFallback


@dc.dataclass(slots=True)
class _RelayDiagnostics:
    """Per-drain collector for categorical echo and delivery diagnostics.

    One collector belongs to one command stream. A synchronous handled sink
    failure disables that drain. Bounded presentation records one result entry
    per stream/category pair and counts repeated losses separately. The
    dropped-byte totals are internal diagnostics read only by saturation tests.
    """

    fallbacks: list[RelayFallback] = dc.field(default_factory=list)
    _coalesced_counts: dict[tuple[EchoStream, EchoErrorCategory], int] = dc.field(
        default_factory=dict,
        repr=False,
    )
    _coalesced_dropped_bytes: dict[tuple[EchoStream, EchoErrorCategory], int] = (
        dc.field(default_factory=dict, repr=False)
    )
    is_settled: bool = False

    def record(
        self,
        fallback: RelayFallback,
        *,
        dropped_bytes: int = 0,
    ) -> None:
        """Retain one bounded delivery record per stream and category."""
        key = (fallback.stream, fallback.error_category)
        previous_count = self._coalesced_counts.get(key, 0)
        if previous_count == 0:
            self.fallbacks.append(fallback)
        self._coalesced_counts[key] = _saturating_add(previous_count, 1)
        if dropped_bytes:
            previous_bytes = self._coalesced_dropped_bytes.get(key, 0)
            self._coalesced_dropped_bytes[key] = _saturating_add(
                previous_bytes,
                dropped_bytes,
            )

    def settle(self) -> None:
        """Publish the collected records for the owning command's result.

        Idempotent: the reconciliation paths run exactly once per drain, and a
        second call keeps whichever record list that call captured.
        """
        self.is_settled = True

    def snapshot(self) -> tuple[RelayFallback, ...]:
        """Return the collected records, or ``()`` before the drain settled.

        A drain that never settled — cancelled or abandoned during teardown —
        leaves its records unread: those diagnostics remain on the echo
        observation channel, so callers on a non-result path see ``()``.

        Returns
        -------
        tuple[RelayFallback, ...]
            The records collected before settlement, empty when the drain
            never settled or recorded nothing.
        """
        if not self.is_settled:
            return ()
        return tuple(self.fallbacks)


@dc.dataclass(slots=True)
class _EchoGuard:
    """Mutable holder tracking whether echo is disabled for one drain."""

    disabled: bool = False


@dc.dataclass(slots=True)
class _MirrorCursor:
    """Presentation-only record of whether a mirrored sink is mid-line.

    Shared with the idle heartbeat, which needs to know whether the last bytes
    echoed to the parent's stderr ended a line: a keepalive written now would
    otherwise become the tail of an unfinished mirrored line. Recording the
    position here, on the echo path, keeps the diagnostic free of any
    knowledge about the child's stream, and nothing in this class can affect
    what was captured.
    """

    is_mid_line: bool = False

    def note(self, chunk: bytes) -> None:
        """Record one written echo chunk; an empty chunk changes nothing."""
        if chunk:
            self.is_mid_line = not chunk.endswith(b"\n")


__all__ = ["_EchoGuard", "_MirrorCursor", "_RelayDiagnostics"]
