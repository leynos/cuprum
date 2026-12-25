"""Contract tests for capturing a child's output pipe before it exits.

The stalled-run diagnostic needs a child's stdout pipe name, but the kernel
releases a process's descriptors at exit, so ``/proc/<pid>/fd`` is already empty
by the time an exited child can be observed. The name therefore has to be
recorded while the child is still alive, and these tests pin that timing
contract: what the tracker captures on ``start``, and that the capture survives
the child's exit.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import select
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed interpreter argv, no shell.
import sys
import time
import typing as typ
from unittest import mock

import pytest

from cuprum.events import ExecEvent
from cuprum.program import Program
from tests.behaviour._native_pipeline_hand_off import (
    _ProgressTracker,
    _snapshot_child,
    _stdout_parent_output,
)
from tests.helpers.process_state import child_pipes, process_state

_READY_TIMEOUT_S = 5.0
_EXIT_TIMEOUT_S = 5.0
_REAP_TIMEOUT_S = 5.0
_READY_MARKER = b"r"
_UNCOLLECTED_PAYLOAD = b"uncollected output"
_GATED_STDOUT_SCRIPT = (
    "import select, sys\n"
    "sys.stdout.buffer.write(b'r')\n"
    "sys.stdout.buffer.flush()\n"
    "select.select([sys.stdin], [], [], 5)\n"
)
_WRITING_STDOUT_SCRIPT = (
    "import sys\n"
    "sys.stdout.buffer.write(b'uncollected output')\n"
    "sys.stdout.buffer.flush()\n"
)


def _start_event(pid: int | None) -> ExecEvent:
    """Build the real ``start`` event the tracker's capture hook observes.

    Returns
    -------
    ExecEvent
        A ``start`` event carrying the child's pid and no tags.
    """
    return ExecEvent(
        phase="start",
        program=Program("cat"),
        argv=("cat",),
        cwd=None,
        env=None,
        pid=pid,
        timestamp=0.0,
        line=None,
        exit_code=None,
        duration_s=None,
        tags={},
    )


def _pipe_name(fd: int) -> str:
    """Return the pipe name from this process's descriptor ``fd``."""
    return str(pathlib.Path(f"/proc/self/fd/{fd}").readlink())


def _spawn_gated_child() -> subprocess.Popen[bytes]:
    """Start a child that announces stdout readiness and waits on stdin."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell.
        [sys.executable, "-c", _GATED_STDOUT_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )


def _spawn_output_child() -> subprocess.Popen[bytes]:
    """Start a child that writes the uncollected payload to stdout and exits."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell.
        [sys.executable, "-c", _WRITING_STDOUT_SCRIPT],
        stdout=subprocess.PIPE,
    )


def _await_ready(process: subprocess.Popen[bytes]) -> None:
    """Wait for the child's one-byte readiness marker on its stdout pipe."""
    assert process.stdout is not None, "the child must expose its stdout pipe"
    read_fd = process.stdout.fileno()
    readable, _, _ = select.select([read_fd], [], [], _READY_TIMEOUT_S)
    assert readable, f"the child must signal readiness within {_READY_TIMEOUT_S:g}s"
    marker = os.read(read_fd, len(_READY_MARKER))
    assert marker == _READY_MARKER, (
        f"the child must signal readiness with {_READY_MARKER!r}, got {marker!r}"
    )


def _await_exit(pid: int) -> None:
    """Wait for ``pid`` to reach a state procfs reports as exited."""
    deadline = time.monotonic() + _EXIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if process_state(pid).exited:
            return
        time.sleep(0.01)
    pytest.fail(
        f"child {pid} did not report an exited state within {_EXIT_TIMEOUT_S:g}s"
    )


def _stop_and_reap(process: subprocess.Popen[bytes]) -> None:
    """Kill *process* if it still runs, then reap it within a bound."""
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=_REAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired as timeout:
            pytest.fail(
                f"child {process.pid} was not reaped within "
                f"{_REAP_TIMEOUT_S:g}s: {timeout}"
            )


def _close_streams(process: subprocess.Popen[bytes]) -> None:
    """Close the parent's pipe streams, ignoring close errors."""
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


@pytest.mark.skipif(
    not pathlib.Path("/proc/self/fd").is_dir(),
    reason="the stdout pipe identity requires Linux procfs",
)
def test_the_tracker_records_the_stdout_pipe_of_a_started_child() -> None:
    """A ``start`` observation captures the child's stdout pipe while it lives."""
    process = _spawn_gated_child()
    try:
        _await_ready(process)
        assert process.stdout is not None, "the child must expose its stdout pipe"
        tracker = _ProgressTracker()
        tracker.observe(_start_event(process.pid))

        assert process.pid in tracker.pids, "a started child must be tracked by pid"
        assert tracker.stdout_target_by_pid.get(process.pid) == _pipe_name(
            process.stdout.fileno()
        ), (
            "the child's stdout pipe name must be recorded at start, "
            f"got {tracker.stdout_target_by_pid!r}"
        )
    finally:
        try:
            _stop_and_reap(process)
        finally:
            _close_streams(process)


@pytest.mark.skipif(
    not pathlib.Path("/proc/self/fd").is_dir(),
    reason="the stdout pipe identity requires Linux procfs",
)
def test_the_captured_pipe_name_outlives_the_child() -> None:
    """A name recorded on start still resolves a parent read end after exit.

    This is the whole reason the capture is deferred to ``start``: sampled at
    stall time the child's own descriptors are gone, so a naive lookup would
    find nothing precisely when the diagnostic needs the evidence.
    """
    process = _spawn_output_child()
    try:
        assert process.stdout is not None, "the child must expose its stdout pipe"
        read_fd = process.stdout.fileno()
        tracker = _ProgressTracker()
        tracker.pids.add(process.pid)
        tracker.stdout_target_by_pid[process.pid] = _pipe_name(read_fd)
        _await_exit(process.pid)

        pipes_after_exit = child_pipes(process.pid)
        snapshot = _snapshot_child(process.pid, tracker)

        assert not pipes_after_exit, (
            "the premise of the capture: an exited child exposes no descriptors, "
            f"found {pipes_after_exit!r}"
        )
        assert snapshot.process.exited, "the child must be observed as exited"
        assert snapshot.stdout_parent is not None, (
            "the recorded pipe name must still resolve the parent's read end"
        )
        assert snapshot.stdout_parent.pending_bytes == len(_UNCOLLECTED_PAYLOAD), (
            "the uncollected payload must be measurable, got "
            f"{snapshot.stdout_parent!r}"
        )
        returncode = process.wait(timeout=_REAP_TIMEOUT_S)
        assert returncode == 0, (
            f"the exiting child must report success, got {returncode!r}"
        )
    finally:
        try:
            _stop_and_reap(process)
        finally:
            _close_streams(process)


def test_stop_and_reap_fails_when_a_child_never_reaps() -> None:
    """A child that outlives both bounded waits fails instead of passing."""
    process = mock.Mock(spec=subprocess.Popen, pid=6262)
    process.poll.return_value = None
    process.wait.side_effect = subprocess.TimeoutExpired("child", _REAP_TIMEOUT_S)

    with pytest.raises(pytest.fail.Exception) as failure:
        _stop_and_reap(typ.cast("subprocess.Popen[bytes]", process))

    assert "6262" in str(failure.value), (
        f"the failure must name the unreaped child, got {failure.value!s}"
    )
    assert process.mock_calls == [
        mock.call.poll(),
        mock.call.kill(),
        mock.call.wait(timeout=_REAP_TIMEOUT_S),
        mock.call.kill(),
        mock.call.wait(timeout=_REAP_TIMEOUT_S),
    ], f"both bounded waits must be attempted, got {process.mock_calls!r}"


def test_an_unrecorded_child_yields_no_parent_output() -> None:
    """A child with no recorded pipe name contributes no stdout evidence."""
    assert _stdout_parent_output(None) is None, (
        "an unknown pipe name cannot resolve a parent read end"
    )


@pytest.mark.skipif(
    not pathlib.Path("/proc/self/fd").is_dir(),
    reason="the stdout pipe identity requires Linux procfs",
)
def test_a_name_this_process_no_longer_holds_yields_no_parent_output() -> None:
    """A pipe whose parent end was closed is reported as absent, not as zero."""
    read_fd, write_fd = os.pipe()
    target = _pipe_name(read_fd)
    os.close(read_fd)
    os.close(write_fd)

    assert _stdout_parent_output(target) is None, (
        "a closed read end must be reported as absent rather than as empty"
    )
