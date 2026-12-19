"""The echo witness: each contributor's text reaches the sink exactly once.

Split from :mod:`tests.helpers.event_parity.mode_rules` so each module stays
within the repository's file-size ceiling. A pipeline's stderr and a concurrent
pair's stdout share one sink, and the order the stages interleave in is not
fixed: a read may return one child's bytes in several chunks with the other
child's output between them. The sink is therefore compared as an interleaving
of the contributors, not as a contiguous run of each contributor's text, while
still rejecting a contribution that arrives twice or not at all.
"""

from __future__ import annotations

import functools
import typing as typ

from tests.helpers.event_parity import workload
from tests.helpers.event_parity.expectation import _stage_count
from tests.helpers.event_parity.spec import (
    Rule,
    _Finding,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.event_parity.runner import CellRun

# The divergence a sink shows when it is not one interleaving of the
# contributors: a duplicated contribution, an omitted one, or text no
# contributor wrote all present the same way.
_ECHO_MISMATCH = "each stage's text exactly once, in any interleaving, and nothing else"


def _echo_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check each stage's own text reached the echo sink exactly when echo is on.

    A pipeline's stderr and a concurrent pair's stdout share one sink, and the
    order the stages interleave in is not fixed, so the sink is checked as an
    interleaving: each contributing stage's text appears exactly once, in the
    order that stage wrote it, and nothing else is present. A single
    contributor must be the sink's whole text, which is what makes a truncated
    echo visible.

    Returns
    -------
    tuple[list[_Finding], int]
        The echo witnesses that did not hold, and one examined item.
    """
    mode = run.cell.mode
    findings: list[_Finding] = []
    for stream_index, stream in enumerate(("stdout", "stderr")):
        echoed = run.echoed[stream_index]
        contributors = _contributors(run, stream)
        problems = _echo_problems(echoed, contributors, wants=mode.echo)
        if problems is not None:
            findings.append(
                _Finding(
                    rule=Rule.MODE,
                    field="echo",
                    location=f"stream={stream}",
                    expected=f"{stream}: {problems}",
                    actual=echoed,
                )
            )
    return findings, 1


def _echo_problems(
    echoed: str,
    contributors: cabc.Sequence[str],
    *,
    wants: bool,
) -> str | None:
    """Return what is wrong with an echo sink's text, or ``None`` if it is right.

    Returns
    -------
    str | None
        ``_ECHO_MISMATCH`` when the sink is not one interleaving of the
        contributors, or ``None`` when it is.
    """
    if not wants:
        return None if not echoed else "no echo was asked for, so nothing"
    if not contributors:
        return None if not echoed else "no stage wrote this stream"
    if len(contributors) == 1:
        return None if echoed == contributors[0] else "the whole stream text"
    return None if _is_interleaving(echoed, contributors) else _ECHO_MISMATCH


def _is_interleaving(echoed: str, contributors: cabc.Sequence[str]) -> bool:
    """Whether ``echoed`` merges the contributors, each consumed once in order.

    The contributors need not be contiguous: a chunk from one child may sit
    between two chunks of another, which is why a substring count cannot decide
    this. The search advances through ``echoed`` one character at a time,
    taking each character from one contributor that still has it as its next
    character, and succeeds only when every contributor is exhausted exactly as
    ``echoed`` ends. That rejects a duplicated contributor (its text cannot
    supply the surplus characters) and an omitted one (its characters never
    appear in the sink's order).

    Returns
    -------
    bool
        ``True`` when the sink is an interleaving of all the contributions.
    """
    lengths = tuple(len(text) for text in contributors)

    @functools.cache
    def consume(position: int, taken: tuple[int, ...]) -> bool:
        """Whether the rest of the sink can be built from the rest of each text."""
        if position == len(echoed):
            return taken == lengths
        return any(
            taken[index] < length
            and text[taken[index]] == echoed[position]
            and consume(
                position + 1,
                (*taken[:index], taken[index] + 1, *taken[index + 1 :]),
            )
            for index, (text, length) in enumerate(
                zip(contributors, lengths, strict=True)
            )
        )

    return consume(0, (0,) * len(contributors))


def _contributors(run: CellRun, stream: str) -> list[str]:
    """Return the text each stage writes to a stream a parent-side consumer reads.

    Returns
    -------
    list[str]
        One text per contributing stage, in stage order; empty for a stream no
        consumer sees, such as a pipeline's interior stdout.
    """
    stages = _stage_count(run.cell)
    texts: list[str] = []
    for index in range(stages):
        subject = run.cell.subject.value
        if stream not in workload.consumed_streams(subject, index, stages):
            continue
        payload = workload.literal_text(subject, index)[stream]
        texts.append(
            payload.decode("utf-8", errors="replace")
            if isinstance(payload, bytes)
            else payload
        )
    return texts


__all__ = ["_ECHO_MISMATCH", "_echo_problems", "_echo_witness"]
