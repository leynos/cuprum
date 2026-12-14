"""The mode rule: every output mode must witness itself.

Capture, echo, and the caller's callback each leave a separate trace. A cell
passes only if its trace is present exactly when the mode was on, which is what
stops a cell passing because its mode never took effect.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from tests.helpers.event_parity import matrix
from tests.helpers.event_parity.spec import Expectation, Rule, _Finding

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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
    violations = capture_findings + echo_findings + callback_findings
    return violations, capture_checks + echo_checks + callback_checks


_CAPTURE_SUBJECTS = frozenset({matrix.Subject.COMMAND, matrix.Subject.PIPELINE})


def _capture_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check captured text is present exactly when capture is on.

    Line iteration and byte mode read stdout through their own sink, so their
    result is not the capture witness; only a command or pipeline result is.

    Returns
    -------
    tuple[list[_Finding], int]
        The capture witnesses that did not hold, and one if it was examined.
    """
    if run.cell.subject not in _CAPTURE_SUBJECTS:
        return [], 0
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
        if captured.text is not None:
            yield _Finding(
                rule=Rule.MODE,
                field="capture",
                location=captured.location,
                expected=None,
                actual=captured.text,
            )
        return
    expected = _present_lines(captured.run.expectation, captured.stage, captured.stream)
    missing = [
        line for line in expected if captured.text is None or line not in captured.text
    ]
    if missing:
        yield _Finding(
            rule=Rule.MODE,
            field="capture",
            location=captured.location,
            expected=f"captured text containing {missing!r}",
            actual=captured.text,
        )


def _echo_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check echoed text is present exactly when echo is on for that stream."""
    mode = run.cell.mode
    findings: list[_Finding] = []
    for stream_index, stream in enumerate(("stdout", "stderr")):
        echoed = run.echoed[stream_index]
        should_echo = mode.echo and _echo_stream_written(run, stream)
        if should_echo and not echoed:
            findings.append(
                _Finding(
                    rule=Rule.MODE,
                    field="echo",
                    location=f"stream={stream}",
                    expected="echoed text",
                    actual=echoed,
                )
            )
        if not should_echo and echoed:
            findings.append(
                _Finding(
                    rule=Rule.MODE,
                    field="echo",
                    location=f"stream={stream}",
                    expected="",
                    actual=echoed,
                )
            )
    return findings, 1


def _callback_witness(run: CellRun) -> tuple[list[_Finding], int]:
    """Check the caller's callback received lines exactly when it was set."""
    wants = run.cell.mode.line_callback
    delivered = len(run.callback_lines)
    if wants and not delivered:
        return [
            _Finding(
                rule=Rule.MODE,
                field="callback",
                location="whole run",
                expected="at least one delivered line",
                actual=delivered,
            )
        ], 1
    if not wants and delivered:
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


def _present_lines(
    expectation: Expectation,
    stage: int,
    phase: str,
) -> tuple[str, ...]:
    """Return the non-empty literal lines capture must contain for a stream."""
    if expectation.is_silent or stage >= len(expectation.stages):
        return ()
    return tuple(line for line in getattr(expectation.stages[stage], phase) if line)


def _echo_stream_written(run: CellRun, stream: str) -> bool:
    """Whether any stage the run actually ran wrote to a stream."""
    expectation = run.expectation
    if stream == "stdout":
        # Line iteration and byte mode always consume stdout, so echo reaches
        # it even when the cell's mode says nothing about capture.
        return any(stage.stdout for stage in expectation.stages)
    return any(stage.stderr for stage in expectation.stages)
