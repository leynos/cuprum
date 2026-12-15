"""How a byte-bounded accumulator reports what it discarded.

Two policies bound retention by discarding part of the stream: the tail policy
keeps the most recent bytes and drops the head, and the head policy keeps the
first bytes and drops the tail. Their *retention* differs — different bytes
survive, different arithmetic decides the drop count, different trim repairs
the surviving edge — but their *reporting* is identical: both build one
:class:`~cuprum.capture_policy.CapturedStream` naming the policy, the whole
stream's length, and the exact drop count, and both publish a single
:class:`~cuprum.capture_events.CaptureEvent` the first time they are finalized.

That reporting is one coherent operation, so it lives here rather than as two
copies. The accumulators keep their own retention; only the record-and-event
tail of ``finalize`` is shared. Keeping it here also keeps the module graph
acyclic: :mod:`cuprum._capture_accumulators` imports
:mod:`cuprum._capture_head_accumulator` to dispatch between them, so neither
accumulator module can host a helper the other imports. A leaf both may import
is the only place the shared tail can live.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._capture_decode import _DecodeSettings, _render
from cuprum._capture_types import CaptureFinal
from cuprum.capture_events import CaptureEvent, CaptureEventCategory
from cuprum.capture_observation import _emit_capture_event
from cuprum.capture_policy import CapturedStream, CapturePolicy, policy_kind

if typ.TYPE_CHECKING:
    from cuprum.capture_policy import CaptureStreamName

__all__ = ["_BoundedReport", "_report_bounded_capture"]


@dc.dataclass(frozen=True, slots=True)
class _BoundedReport:
    """The facts a bounded capture's final record is built from.

    Grouped rather than passed as six positional parameters because the
    fields travel together and describe one moment: which stream was drained,
    how it is decoded, which policy applied, what survived, how much the stream
    held, and how much the bound dropped. ``already_emitted`` is the only
    mutable fact, and it is carried back out by
    :func:`_report_bounded_capture`'s return rather than stored here.
    """

    stream: CaptureStreamName
    settings: _DecodeSettings
    policy: CapturePolicy
    retained: bytes
    total_bytes: int
    dropped_bytes: int


def _report_bounded_capture(
    report: _BoundedReport,
    *,
    already_emitted: bool,
) -> tuple[CaptureFinal, bool]:
    """Build a bounded capture's final record and publish its truncation once.

    The truncation event describes the run, not each read: ``finalize`` is a
    query some callers repeat, so an event is published only on the first call
    that has a drop to report. The caller owns the "has it been emitted?" flag
    and passes it in as *already_emitted*, receiving back whether it now stands
    true, so the state stays on the accumulator it belongs to rather than
    hidden in this function.

    Parameters
    ----------
    report : _BoundedReport
        The stream, decoding, policy, retained bytes, and exact counts.
    already_emitted : bool
        Whether a truncation event for this stream has already been published.

    Returns
    -------
    tuple[CaptureFinal, bool]
        The finalized payload and record, together with the truncation flag as
        it stands after this call — ``True`` once a non-zero drop has been
        reported.
    """
    emitted = already_emitted
    if report.dropped_bytes and not emitted:
        emitted = True
        _emit_capture_event(
            CaptureEvent(
                stream=report.stream,
                category=CaptureEventCategory.TRUNCATED,
                total_bytes=report.total_bytes,
                dropped_bytes=report.dropped_bytes,
            )
        )
    return (
        CaptureFinal(
            payload=_render(report.retained, report.settings),
            capture=CapturedStream(
                stream=report.stream,
                policy=policy_kind(report.policy),
                total_bytes=report.total_bytes,
                dropped_bytes=report.dropped_bytes,
            ),
        ),
        emitted,
    )
