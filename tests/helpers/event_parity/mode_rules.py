"""The mode rule: every output mode must witness itself.

Capture, echo, and the caller's callback each leave a separate trace. A cell
passes only if its trace is present exactly when the mode was on, which is what
stops a cell passing because its mode never took effect.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from tests.helpers.event_parity import matrix, workload
from tests.helpers.event_parity.expectation import _stage_count
from tests.helpers.event_parity.spec import (
    Rule,
    _Finding,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.lines import LineEvent
    from tests.helpers.event_parity.runner import CellRun


def _mode_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Check each mode witnesses itself: captured, echoed, and delivered as asked.

    Returns
    -------
    tuple[list[_Finding], int]
        The mode witnesses that did not hold, and the number examined.
    """
    capture_findings, capture_checks = _capture_witness(run)
    echo_findings, echo_checks = _echo_witness(run)
    callback_findings, callback_checks = _callback_witness(run)
    overlap_findings, overlap_checks = _overlap_witness(run)
    violations = capture_findings + echo_findings + callback_findings + overlap_findings
    return (
        violations,
        capture_checks + echo_checks + callback_checks + overlap_checks,
    )


def _overlap_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check every concurrent child witnessed its peer before writing.

    Each child writes its witness, then waits for the peer's before writing
    output and records ``saw_peer``. Every child must report it, or the runs
    may never have overlapped and the item would prove nothing about shared
    state. No cell other than a concurrent one has content here.

    Returns
    -------
    tuple[list[_Finding], int]
        The witnesses that never saw a peer, and the number examined.
    """
    if not run.cell.is_concurrent:
        return [], 0
    findings = [
        _Finding(
            rule=Rule.MODE,
            field="overlap",
            location=f"stage={index} witness",
            expected=True,
            actual=witness.saw_peer,
        )
        for index, witness in enumerate(run.witnesses)
        if not witness.saw_peer
    ]
    return findings, len(run.witnesses)


def _capture_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check captured text is present exactly when capture is on.

    Every subject's capture is checked. A command or pipeline result carries
    its own captured text; line iteration and byte mode return a result with
    the same field, so all four read the same way. The expected text is the
    workload's own text for each consumed stream, decoded for a byte run, so
    "captured" means the whole stream rather than merely "something arrived".

    Returns
    -------
    tuple[list[_Finding], int]
        The capture witnesses that did not hold, and one if it was examined.
    """
    findings: list[_Finding] = []
    for stage, captured in enumerate(run.captured):
        for stream_index, stream in enumerate(("stdout", "stderr")):
            captured_stream = _CapturedStream(
                run=run, stage=stage, stream=stream, text=captured[stream_index]
            )
            findings.extend(_capture_findings(captured_stream))
    return findings, 1


@dc.dataclass(frozen=True, slots=True)
class _CapturedStream:
    """One stage's captured text for one stream, and what was asked for."""

    run: CellRun
    stage: int
    stream: str
    text: str | None

    @property
    def location(self) -> str:
        """Render where this captured stream sits."""
        return f"stage={self.stage} stream={self.stream}"


def _capture_findings(captured: _CapturedStream) -> cabc.Iterator[_Finding]:
    """Yield a finding when captured text is present or absent wrongly.

    Yields
    ------
    _Finding
        One finding if the mode and the captured text disagree.
    """
    if not captured.run.cell.mode.capture:
        expected: str | None = None
    elif captured.stream not in _consumed(captured.run, captured.stage):
        expected = None
    else:
        expected = _captured_text(captured.run, captured.stage, captured.stream)
    if captured.text == expected:
        return
    yield _Finding(
        rule=Rule.MODE,
        field="capture",
        location=captured.location,
        expected=expected,
        actual=captured.text,
    )


def _echo_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check each stage's own text reached the echo sink exactly when echo is on.

    A pipeline's stderr and a concurrent pair's stdout share one sink, and the
    order the stages interleave in is not fixed, so the sink is checked as a
    multiset: each contributing stage's text appears exactly once as a
    contiguous run and nothing else is present. A single contributor must be
    the sink's whole text, which is what makes a truncated echo visible.
    ``str.count`` is safe for that because no workload line text occurs as a
    substring of another line.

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
        A description of the first divergence, or ``None`` when the sink holds
        exactly the contributing stages' own text.
    """
    if not wants:
        return None if not echoed else "no echo was asked for, so nothing"
    if not contributors:
        return None if not echoed else "no stage wrote this stream"
    if len(contributors) == 1:
        return None if echoed == contributors[0] else "the whole stream text"
    seen = sum(echoed.count(text) for text in contributors)
    joined = sum(len(text) for text in contributors)
    if seen != len(contributors) or len(echoed) != joined:
        return "each stage's text once, and nothing else"
    return None


def _iterator_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check a ``lines()`` cell's iterator yielded exactly the expected lines.

    The iterator's own deliveries are the only witness that subject produces,
    so they are compared with the workload's lines rather than discarded. Every
    other subject yields nothing here.

    Returns
    -------
    tuple[list[_Finding], int]
        The deliveries that diverged, and one examined item for a lines cell.
    """
    if run.cell.subject is not matrix.Subject.LINES:
        return [], 0
    delivered = [line.text for line in run.iterated_lines]
    expected = [
        text
        for stage in run.expectation.stages
        for stream in ("stdout", "stderr")
        for text in getattr(stage, stream)
    ]
    if delivered == expected:
        return [], 1
    return (
        [
            _Finding(
                rule=Rule.MODE,
                field="iterator",
                location="whole run",
                expected=expected,
                actual=delivered,
            )
        ],
        1,
    )


def _callback_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check the caller's callback received exactly the expected lines.

    With a callback set, every consumed line of every stage is delivered
    exactly once, and each (stage, stream)'s deliveries arrive in write order.
    A pipeline's stderr reaches one callback from every stage, and the order
    between stages is not fixed, so the whole delivery is compared as a
    multiset as well as per (stage, stream). With no callback set, nothing may
    be delivered.

    Returns
    -------
    tuple[list[_Finding], int]
        The delivery divergences, and one examined item.
    """
    wants = run.cell.mode.line_callback
    delivered = [
        (stage, str(line.stream), line.text)
        for line in run.callback_lines
        for stage in [_callback_stage(line, run)]
    ]
    if not wants:
        if delivered:
            return [
                _Finding(
                    rule=Rule.MODE,
                    field="callback",
                    location="whole run",
                    expected=0,
                    actual=delivered,
                )
            ], 1
        return [], 1
    expected = _expected_deliveries(run)
    findings: list[_Finding] = []
    if sorted(delivered) != sorted(expected):
        findings.append(
            _Finding(
                rule=Rule.MODE,
                field="callback",
                location="whole run",
                expected=expected,
                actual=delivered,
            )
        )
    findings.extend(_order_findings(delivered, expected))
    return findings, 1


def _order_findings(
    delivered: cabc.Sequence[tuple[int | None, str, str]],
    expected: cabc.Sequence[tuple[int | None, str, str]],
) -> list[_Finding]:
    """Report a (stage, stream) whose deliveries are not in write order.

    Returns
    -------
    list[_Finding]
        One finding per (stage, stream) whose delivered texts differ from the
        texts the workload wrote there, in order.
    """
    findings: list[_Finding] = []
    keys = {(stage, stream) for stage, stream, _ in expected}
    for stage, stream in sorted(keys, key=lambda key: (str(key[0]), key[1])):
        wanted = [text for s, st, text in expected if (s, st) == (stage, stream)]
        got = [text for s, st, text in delivered if (s, st) == (stage, stream)]
        if got != wanted:
            findings.append(
                _Finding(
                    rule=Rule.MODE,
                    field="callback",
                    location=f"stage={stage} stream={stream}",
                    expected=wanted,
                    actual=got,
                )
            )
    return findings


def _expected_deliveries(run: CellRun) -> list[tuple[int, str, str]]:
    """Return every line the callback must receive, attributable to its stage.

    Returns
    -------
    list[tuple[int, str, str]]
        One (stage, stream, text) per consumed line, in write order per stage.
    """
    deliveries: list[tuple[int, str, str]] = []
    for stage in run.expectation.stages:
        for stream in ("stdout", "stderr"):
            deliveries.extend(
                (stage.index, stream, text) for text in getattr(stage, stream)
            )
    return deliveries


def _callback_stage(line: LineEvent, run: CellRun) -> int | None:
    """Return the stage a callback delivery belongs to, from its text.

    A ``LineEvent`` carries no argv and no tags, so its text — unique per
    (stage, stream) in the workload — is the only non-circular attribution.

    Returns
    -------
    int | None
        The stage index, or ``None`` when no single stage explains the text.
    """
    for stage in run.expectation.stages:
        if line.text in {*stage.stdout, *stage.stderr}:
            return stage.index
    return None


def _consumed(run: CellRun, stage: int) -> tuple[str, ...]:
    """Return the streams of one stage a parent-side consumer reads.

    Returns
    -------
    tuple[str, ...]
        The consumed stream names, which exclude a pipeline's interior stdout.
    """
    return workload.consumed_streams(
        run.cell.subject.value, stage, _stage_count(run.cell)
    )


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


def _captured_text(run: CellRun, stage: int, stream: str) -> str:
    """Return the text one stage's captured stream must hold.

    Returns
    -------
    str
        The workload's own text for that stream, decoded for a byte run.
    """
    payload = workload.literal_text(run.cell.subject.value, stage)[stream]
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return payload
