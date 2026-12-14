"""The accumulator that keeps the head of a stream and drains the rest.

:class:`~cuprum.capture_policy.BoundedCapture` retains the most recent bytes of
a stream; this module holds
:class:`~cuprum.capture_policy.HeadBoundedCapture`'s accumulator, which keeps
the *earliest* bytes instead. The two are deliberately separate modules for the
same reason the file-backed accumulator is separate: each is a whole retention
policy with its own arithmetic, and keeping them apart is what lets
:mod:`cuprum._capture_accumulators` stay a small dispatch surface.

The retention rule is the simplest it could be — copy bytes until the bound is
reached, then discard every later chunk — but three details are load-bearing.

First, the accumulator keeps **draining** past the bound. It never stops the
read loop, closes the pipe, or signals the child: the drain serves echo, live
delivery, and a downstream stage from the same chunks, and a policy that
retained less by *reading* less would change what those consumers receive. It
retains less by keeping less.

Second, the *trailing* edge of the retained head may sit inside a code point.
The trim that repairs it is :func:`cuprum._capture_decode._trim_head_to_code_point`,
applied at finalization to the bytes actually kept, and the bytes it costs are
counted as dropped so the reported total stays exact.

Third, the drop count is computed from the retained bytes rather than stored,
so a repeated ``finalize`` returns the same record. ``finalize`` is a query some
callers repeat, and a count that grew on each read would break
``dropped + retained == total`` for the record the caller actually holds.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._capture_decode import (
    _DecodeSettings,
    _render,
    _trim_head_to_code_point,
)
from cuprum._capture_types import CaptureFinal
from cuprum.capture_events import CaptureEvent, CaptureEventCategory
from cuprum.capture_observation import _emit_capture_event
from cuprum.capture_policy import CapturedStream, HeadBoundedCapture, policy_kind

if typ.TYPE_CHECKING:
    from cuprum.capture_policy import CaptureStreamName

__all__ = ["_HeadAccumulator"]


@dc.dataclass(slots=True)
class _HeadAccumulator:
    """Retain the first ``max_bytes`` of the child's stream, discard the rest.

    Retention is bounded by construction: once the buffer holds ``max_bytes``,
    every later chunk is counted and dropped rather than appended, so a child
    that never stops writing never grows the parent's retention past
    ``max_bytes`` plus the chunk in flight. The retained head is a prefix;

    its trailing edge, where the bound cut the stream, is trimmed to a code-point
    boundary at finalization, and the bytes that trim costs are counted as
    dropped, so the reported drop count is exact.

    The bound is on **bytes**, not characters, and ``total_bytes`` reports the
    child's whole output rather than the retained head, so a caller can always
    tell how much was discarded.
    """

    max_bytes: int
    stream: CaptureStreamName
    settings: _DecodeSettings
    _buffer: bytearray = dc.field(init=False, default_factory=bytearray)
    _total: int = dc.field(init=False, default=0)
    # Whether the truncation event has already been published. ``finalize`` is
    # a query called again by some callers, and the event describes the run
    # once rather than once per read.
    _truncation_emitted: bool = dc.field(init=False, default=False)

    async def absorb(self, chunk: bytes) -> None:
        """Append what still fits the bound, then only count the rest."""
        self._total += len(chunk)
        room = self.max_bytes - len(self._buffer)
        if room > 0:
            self._buffer += chunk[:room]

    async def finalize(self) -> CaptureFinal:
        """Render the retained head and report the bytes it dropped.

        The reported count is computed, not stored: two calls over the same
        retained buffer must agree even when the second one trims a cut head
        again. Only the truncation event is remembered, so a repeated read does
        not publish the same outcome twice.

        Returns
        -------
        CaptureFinal
            The rendered head together with the record of how much of the
            stream reached the accumulator and how much of that was discarded.
        """
        raw = bytes(self._buffer)
        # A text run decodes its capture, and only a cut can land inside a code
        # point. A byte-exact head is the child's own bytes, and an uncut stream
        # has no damaged edge, so both are returned untouched.
        cut = len(raw) < self._total
        retained = (
            raw
            if self.settings.capture_bytes or not cut
            else _trim_head_to_code_point(raw, self.settings)
        )
        dropped = self._total - len(retained)
        if dropped and not self._truncation_emitted:
            self._truncation_emitted = True
            _emit_capture_event(
                CaptureEvent(
                    stream=self.stream,
                    category=CaptureEventCategory.TRUNCATED,
                    total_bytes=self._total,
                    dropped_bytes=dropped,
                )
            )
        return CaptureFinal(
            payload=_render(retained, self.settings),
            capture=CapturedStream(
                stream=self.stream,
                policy=policy_kind(HeadBoundedCapture(max_bytes=self.max_bytes)),
                total_bytes=self._total,
                dropped_bytes=dropped,
            ),
        )

    async def cleanup(self) -> None:
        """Release the retained head; there is nothing on disk to remove."""
        self._buffer = bytearray()
