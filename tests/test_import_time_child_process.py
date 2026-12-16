"""Tests for the import benchmark's fresh child-process invocation.

These exercise the boundary that launches a real interpreter, bounds its output,
and enforces the deadline, so they use genuine child processes rather than a
stub. Timing is not asserted; the observable outcomes are the module count, the
captured line, and the typed failure each broken tree produces.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import typing as typ

import pytest

from benchmarks import _import_time_child as child
from benchmarks import _import_time_readers as readers
from benchmarks import import_time_benchmark as bench
from tests.helpers.import_time import suite_root

if typ.TYPE_CHECKING:
    import pathlib as pth

# Every case here launches a real child whose pipes the parent drains with
# `selectors`, which watches pipes on POSIX only. `pump_streams` refuses the
# unsupported platform explicitly, and these cases would exercise that refusal
# rather than the behaviour they name.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="The benchmark drains child pipes with POSIX selectors.",
)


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


def test_parse_child_stdout_tolerates_a_prefix_without_a_newline() -> None:
    """A package that prints without a newline does not corrupt the record.

    `print("loading", end="")` leaves the cursor mid-line, so an unprefixed
    measurement record would be glued to it and fail to parse even though the
    import succeeded.
    """
    stdout = "loading\nimport=12.5 modules=7\n"

    import_ms, modules, _ = child._parse_stdout("import cuprum", stdout, total_ms=1.0)

    assert import_ms == pytest.approx(12.5), "the record must still parse"
    assert modules == 7, "the module count must still parse"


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


def test_a_watchdog_kill_is_classified_the_same_every_time(
    tmp_path: pth.Path,
) -> None:
    """Repeating the deadline kill never misreports it as an import failure.

    A single run is not enough: the guard used to wait on the same ``Popen``
    as the caller, so its record of the kill could be lost, and the failure
    showed up in roughly one run in fifteen. Repeating the kill exercises the
    interleaving often enough to fail reliably if the race returns.
    """
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nimport time\n\ntime.sleep(30)\n',
    )

    for _ in range(30):
        with pytest.raises(child.subprocess.TimeoutExpired, match=r"did not finish"):
            bench.measure_once(root, "import cuprum", timeout_s=0.15)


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


def test_the_pump_refuses_a_platform_without_pipe_selectors() -> None:
    """A non-POSIX platform is refused by name, not left to fail later.

    The refusal is driven through the injected platform so the case is
    testable: CPython defines ``SelectSelector`` on every platform, so the
    class alone cannot say whether a pipe can be watched.
    """
    with pytest.raises(child.PumpUnsupportedError, match="'nt' is not supported"):
        readers._open_pipe_selector(os_name="nt")


def test_a_self_terminated_child_is_not_reported_as_a_timeout(
    tmp_path: pth.Path,
) -> None:
    """A signal exit the watchdog did not cause keeps its own failure.

    The terminator's decision is recorded as it acts. Inferring a timeout from
    "negative return code and the deadline has passed" misreports a child that
    ended itself with a signal, because the drain can reach the deadline after
    the child is already gone.

    That is arranged here: the child leaves a descendant holding its stdout
    open and then kills itself. The pump cannot reach end-of-file until the
    deadline, so the clock has passed it while the watchdog never acted.
    """
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\n'
        "import os\n"
        "import signal\n"
        "import subprocess\n"
        "import sys\n\n"
        "# The descendant inherits stdout, so the parent's drain sees no EOF.\n"
        "descendant = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(20)']\n"
        ")\n"
        "# Record its pid so the test can reap it; the child is about to die.\n"
        "import pathlib\n"
        "pathlib.Path(sys.argv[1], 'descendant.pid').write_text(\n"
        "    str(descendant.pid), encoding='utf-8'\n"
        ")\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n",
    )

    # The deadline must outlast child start-up and the spawn, or a loaded host
    # makes the terminator act first and the case tests the wrong branch; the
    # descendant then holds the pipe well past it, which is what puts the clock
    # beyond the deadline while the watchdog never acted.
    try:
        with pytest.raises(ImportError):
            bench.measure_once(root, "import cuprum", timeout_s=3.0)
    finally:
        # The child is gone but its descendant is not, so reap it here rather
        # than leaving a 20-second process behind for the rest of the suite.
        pid_file = root / "cuprum" / "descendant.pid"
        if pid_file.exists():
            pid = int(pid_file.read_text(encoding="utf-8"))
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_a_pump_failure_propagates_rather_than_masquerading(
    tmp_path: pth.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pump that cannot watch pipes fails the sample with its own reason.

    The pump runs on a thread, so an exception there is invisible to the caller
    unless it is recorded. Without that, an unsupported platform would look like
    a parse failure or a timeout. The original type is what the caller sees, so
    an unsupported platform stays distinguishable from a broken pipe.
    """
    root = suite_root(tmp_path, "tree", '"""Package."""\n')

    def refuse() -> typ.NoReturn:
        """Stand in for a selector that cannot watch pipes."""
        reason = "no pipe selector here"
        raise child.PumpUnsupportedError(reason)

    monkeypatch.setattr("benchmarks._import_time_readers._open_pipe_selector", refuse)

    with pytest.raises(child.PumpUnsupportedError, match="no pipe selector here"):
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
