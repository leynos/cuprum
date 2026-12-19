r"""The byte-mode capture witness: raw bytes, not decoded text.

Split from :mod:`tests.helpers.event_parity.mode_rules` so each module stays
within the repository's file-size ceiling. A byte-mode cell's captured payload
is compared against the workload's own bytes rather than its decoded text,
because decoding a byte run with ``errors="replace"`` maps every undecodable
byte to the same replacement character: ``b"\\xff-raw"`` and ``b"\\xfe-raw"``
decode to the same text, so a defect that changed an invalid byte would pass a
decoded comparison. Comparing raw bytes catches it.
"""

from __future__ import annotations

import typing as typ

from tests.helpers.event_parity import workload
from tests.helpers.event_parity.spec import Rule, _Finding

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.event_parity.runner import CellRun


def raw_capture_findings(
    run: CellRun,
    stage: int,
    stream: str,
    raw: bytes | None,
) -> cabc.Iterator[_Finding]:
    """Yield a finding when a byte cell's raw capture disagrees with the workload.

    Parameters
    ----------
    run:
        The completed cell run.
    stage:
        The stage whose capture is checked.
    stream:
        ``stdout`` or ``stderr``.
    raw:
        The raw bytes the result carried for this stream, or ``None`` when the
        stream was not captured.

    Yields
    ------
    _Finding
        One finding if the raw bytes and the mode disagree.
    """
    if not run.cell.mode.capture:
        expected: bytes | None = None
    elif stream not in _consumed(run, stage):
        expected = None
    else:
        expected = _captured_bytes(run, stage, stream)
    if raw == expected:
        return
    yield _Finding(
        rule=Rule.MODE,
        field="capture",
        location=f"stage={stage} stream={stream}",
        expected=expected,
        actual=raw,
    )


def _captured_bytes(run: CellRun, stage: int, stream: str) -> bytes:
    """Return the raw bytes one stage's captured stream must hold.

    The byte-mode workload writes bytes, so its literal is taken as it is; a
    text subject's literal is encoded for the same read.

    Returns
    -------
    bytes
        The workload's own bytes for that stream.
    """
    payload = workload.literal_text(run.cell.subject.value, stage)[stream]
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return payload


def _consumed(run: CellRun, stage: int) -> tuple[str, ...]:
    """Return the streams of one stage a parent-side consumer reads.

    Returns
    -------
    tuple[str, ...]
        The consumed stream names, which exclude a pipeline's interior stdout.
    """
    stages = workload.stage_count(run.cell.subject.value)
    return workload.consumed_streams(run.cell.subject.value, stage, stages)


__all__ = ["raw_capture_findings"]
