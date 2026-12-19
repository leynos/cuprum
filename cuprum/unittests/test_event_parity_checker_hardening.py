"""The checker reports malformed input instead of crashing on it.

Two defects found in review share a shape: an input the checker is supposed to
*report* instead made it misbehave. A callback delivery whose stage could not
be attributed carries ``None``, which cannot be ordered against an ``int`` stage
key, so sorting the multiset raised ``TypeError`` rather than producing a
report; and a fault installer that raised midway left its earlier patch in
place, because the block never started and ``__exit__`` never ran.

Both are driven through the function that carries the defect, not a helper
beside it: the callback case runs a real cell and injects one delivery whose
text no stage wrote, which is the only way a ``None`` stage key arises.
"""

from __future__ import annotations

import dataclasses as dc
import sys
import typing as typ

import pytest

import cuprum._command_internals as command_internals
import cuprum._pipeline_observation as pipeline_observation
from cuprum.lines import LineEvent
from tests.helpers.event_parity import checks, faults, matrix, mode_rules, runner

if typ.TYPE_CHECKING:
    import pathlib

_CLOCK_MODULES = (command_internals, pipeline_observation)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="a Windows launcher stub reports a different pid, so the run differs",
)

_CALLBACK_CELL = matrix.Cell(
    subject=matrix.Subject.COMMAND,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=True),
)


def _run(tmp_path: pathlib.Path) -> checks.CellRun:
    """Run the callback cell in a directory of the test's own.

    Returns
    -------
    checks.CellRun
        The completed run.
    """
    workdir = tmp_path / "cell"
    workdir.mkdir()
    try:
        return runner.run_cell(_CALLBACK_CELL, workdir, _CLOCK_MODULES)
    finally:
        runner.cleanup_workdir(workdir)


def test_an_unattributable_delivery_is_reported_not_raised(
    tmp_path: pathlib.Path,
) -> None:
    """A delivery no stage wrote yields a MODE finding, not a ``TypeError``."""
    run = _run(tmp_path)
    assert not checks.check(run).violations, "the untouched run must be clean"

    # A line whose text belongs to no stage: attribution returns ``None``, and
    # the multiset comparison is where a ``sorted`` call would raise on it.
    orphan = LineEvent(stream="stdout", at=0.0, text="no-stage-wrote-this")
    tampered = dc.replace(run, callback_lines=(*run.callback_lines, orphan))

    findings, _examined = mode_rules._callback_witness(tampered)

    rules = {finding.rule for finding in findings}
    assert checks.Rule.MODE in rules, (
        f"the unattributable delivery must be reported by MODE; got {rules!r}"
    )
    named = [finding for finding in findings if finding.field == "callback"]
    assert named, f"the finding must name the callback; got {findings!r}"


def test_a_non_finite_callback_stamp_is_reported(tmp_path: pathlib.Path) -> None:
    """A ``nan`` stamp fails the finiteness check, not both comparisons."""
    from tests.helpers.event_parity import time_rules

    run = _run(tmp_path)
    assert not checks.check(run).violations, "the untouched run must be clean"

    # The text is a real line, so attribution succeeds and the rule reaches the
    # stamp comparisons — where ``nan`` answers False to both.
    real = run.callback_lines[0]
    tampered = dc.replace(run, callback_lines=(dc.replace(real, at=float("nan")),))

    findings, examined = time_rules._line_stamps_rule(tampered)

    assert examined == 1, f"one delivery must be examined; got {examined}"
    named = [finding for finding in findings if finding.field == "at"]
    assert named, (
        "a nan stamp must be reported on 'at'; "
        f"got {sorted(finding.field for finding in findings)}"
    )
    assert "finite" in str(named[0].expected), (
        f"the finding must name the finiteness expectation; got {named[0].expected!r}"
    )


def test_a_failing_installer_restores_its_earlier_patch() -> None:
    """A fault whose second patch raises leaves no patch from its first."""
    sentinel = object()
    target = _Target()

    class _TwoStep(faults._FaultInstall):
        def _install_halfway(self) -> None:
            """Patch one seam, then fail before the second."""
            self._patch(target, "value", sentinel)
            message = "second seam missing"
            raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="second seam missing"):
        _install(_TwoStep("halfway"))

    assert target.value is not sentinel, (
        "the first patch must be restored when a later one raises"
    )


def _install(install: faults._FaultInstall) -> None:
    """Enter ``install``; the caller supplies the expected exception."""
    with install:
        pytest.fail("the block must not be entered when installation raises")


@dc.dataclass
class _Target:
    """An object with one patchable attribute, standing in for a module."""

    value: object = None
