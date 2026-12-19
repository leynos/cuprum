"""The iterator witness: what a ``SafeCmd.lines()`` cell's iterator delivered.

Split from :mod:`tests.helpers.event_parity.mode_rules` so each module stays
within the repository's file-size ceiling. A ``lines()`` cell's iterator
deliveries are the only witness that subject produces, so they are compared
with the workload's lines rather than discarded.

Ordering is compared per stream, never across streams: a child writes both
pipes and the parent's event loop decides which is drained first, so C9 forbids
depending on stdout preceding stderr. The whole delivery is also compared as a
multiset, which catches a line that arrived twice or was dropped whichever way
the streams interleaved.
"""

from __future__ import annotations

import typing as typ

from tests.helpers.event_parity import matrix
from tests.helpers.event_parity.spec import Rule, _Finding

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.event_parity.runner import CellRun

# One delivery: which stream the line arrived on, and its text.
type _Delivery = tuple[str, str]
_STREAMS = ("stdout", "stderr")


def iterator_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check a ``lines()`` cell's iterator yielded exactly the expected lines.

    Every other subject yields nothing here and examines nothing, so a rule
    that stopped examining ``lines()`` cells is visible rather than silent.

    Parameters
    ----------
    run:
        The completed cell run.

    Returns
    -------
    tuple[list[_Finding], int]
        The deliveries that diverged, and one examined item for a lines cell.
    """
    if run.cell.subject is not matrix.Subject.LINES:
        return [], 0
    delivered = [(str(line.stream), line.text) for line in run.iterated_lines]
    expected = _expected_deliveries(run)
    findings = _multiset_findings(delivered, expected)
    findings.extend(_order_findings(delivered, expected))
    return findings, 1


def _expected_deliveries(run: CellRun) -> list[_Delivery]:
    """Return every (stream, text) a ``lines()`` iterator must yield.

    A ``lines()`` cell has one stage, so both of its streams are expected.

    Returns
    -------
    list[_Delivery]
        One delivery per expected line, in the order the workload writes it
        per stream.
    """
    deliveries: list[_Delivery] = []
    for stage in run.expectation.stages:
        for stream in _STREAMS:
            deliveries.extend((stream, text) for text in getattr(stage, stream))
    return deliveries


def _multiset_findings(
    delivered: cabc.Sequence[_Delivery],
    expected: cabc.Sequence[_Delivery],
) -> list[_Finding]:
    """Return a finding when the whole delivery is not the expected multiset.

    Returns
    -------
    list[_Finding]
        One finding when any line arrived twice, was dropped, or was not
        written by the workload, in any interleaving.
    """
    if sorted(delivered) == sorted(expected):
        return []
    return [
        _Finding(
            rule=Rule.MODE,
            field="iterator",
            location="whole run",
            expected=expected,
            actual=list(delivered),
        )
    ]


def _order_findings(
    delivered: cabc.Sequence[_Delivery],
    expected: cabc.Sequence[_Delivery],
) -> list[_Finding]:
    """Report a stream whose iterator deliveries are not in write order.

    Returns
    -------
    list[_Finding]
        One finding per stream whose delivered texts differ from the workload's
        texts for that stream, in order.
    """
    findings: list[_Finding] = []
    for stream in _STREAMS:
        wanted = [text for name, text in expected if name == stream]
        got = [text for name, text in delivered if name == stream]
        if got != wanted:
            findings.append(
                _Finding(
                    rule=Rule.MODE,
                    field="iterator",
                    location=f"stream={stream}",
                    expected=wanted,
                    actual=got,
                )
            )
    return findings


__all__ = ["iterator_witness"]
