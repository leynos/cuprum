"""Tests for the import benchmark's fresh child-process invocation.

These exercise the boundary that launches a real interpreter, bounds its output,
and enforces the deadline, so they use genuine child processes rather than a
stub. Timing is not asserted; the observable outcomes are the module count, the
captured line, and the typed failure each broken tree produces.
"""

from __future__ import annotations

import typing as typ

import pytest

from benchmarks import _import_time_child as child
from benchmarks import import_time_benchmark as bench
from tests.helpers.import_time import suite_root

if typ.TYPE_CHECKING:
    import pathlib as pth


def test_parse_child_stdout_takes_the_last_measurement_line() -> None:
    """Child noise before the measurement line does not confuse the parser."""
    stdout = "warning: something\nimport=12.5 modules=7\n"

    import_ms, modules, total_ms = child._parse_stdout(
        "import cuprum", stdout, total_ms=99.0
    )

    assert import_ms == pytest.approx(12.5), (
        "the statement time must come from the measurement line"
    )
    assert modules == 7, "the module count must come from the measurement line"
    assert total_ms == pytest.approx(99.0), (
        "the whole-process time is the caller's, not the child's"
    )


def test_parse_child_stdout_rejects_unparsable_output() -> None:
    """Missing output is a parser error, not a zero measurement."""
    with pytest.raises(ValueError, match="cannot parse measurement"):
        child._parse_stdout("import cuprum", "", total_ms=1.0)


def test_measure_once_honours_the_sample_deadline(tmp_path: pth.Path) -> None:
    """A child that blocks in its own import is killed, not waited on."""
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nimport time\n\ntime.sleep(30)\n',
    )

    with pytest.raises(child.subprocess.TimeoutExpired, match=r"did not finish"):
        bench.measure_once(root, "import cuprum", timeout_s=0.2)


def test_measure_once_refuses_oversized_child_output(tmp_path: pth.Path) -> None:
    """A child that floods a stream fails the sample rather than the host."""
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nimport sys\n\nsys.stdout.write(\'x\' * (1024 * 1024))\n',
    )

    with pytest.raises(ValueError, match=r"over the .* bound"):
        bench.measure_once(root, "import cuprum", timeout_s=30.0)


def test_measure_once_refuses_oversized_child_stderr(tmp_path: pth.Path) -> None:
    """A flood on stderr fails the sample too, not just stdout."""
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nimport sys\n\nsys.stderr.write(\'y\' * (1024 * 1024))\n',
    )

    with pytest.raises(ValueError, match=r"to stderr, over the .* bound"):
        bench.measure_once(root, "import cuprum", timeout_s=30.0)


def test_continuous_writer_fails_on_overflow_not_timeout(tmp_path: pth.Path) -> None:
    """A child that writes forever trips the ceiling, not the deadline.

    A reader that only reports overflow at end-of-file would never reach it for
    a continuous writer, and the sample would fail with ``TimeoutExpired`` at
    the deadline instead of the documented ``ValueError``. The generous timeout
    here makes that distinction observable.
    """
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nimport sys\n\n'
        "while True:\n"
        "    sys.stdout.write('x' * 4096)\n",
    )

    with pytest.raises(ValueError, match=r"over the .* bound"):
        bench.measure_once(root, "import cuprum", timeout_s=30.0)
