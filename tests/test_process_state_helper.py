"""Contract tests for Linux process-state diagnostic helpers.

These contracts run against a live host: real procfs entries, a real pipe, a
real zombie. They pin what the helpers answer when the host *does* respond.
The answers they give when it does not -- the degradations the helper module
documents -- cannot be produced by any host state, so they are driven
separately in :mod:`tests.test_process_state_degradations`.

The module also holds a mock-driven failure-path probe,
:func:`test_stop_and_reap_fails_when_both_bounded_waits_expire`, which runs the
shared ``_stop_and_reap`` cleanup contract from
:mod:`cuprum.unittests.test_live_byte_stream_platform` and
:mod:`tests.test_native_pipeline_stdout_capture` against a fake ``Popen`` whose
bounded wait always expires, so each module's cleanup implementation is held
to the same contract.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed interpreter argv, no shell.
import sys
import time
import typing as typ
from unittest import mock

import pytest

from cuprum.unittests.test_live_byte_stream_platform import (
    _stop_and_reap as _platform_stop_and_reap,
)
from tests.helpers.process_state import (
    child_pipes,
    parent_pid_from_stat,
    parent_read_fds,
    parent_write_fds,
    process_state,
    read_end_pending_bytes,
)
from tests.test_native_pipeline_stdout_capture import (
    _stop_and_reap as _stdout_stop_and_reap,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")
def test_process_state_reports_the_current_process() -> None:
    """The current process has an available non-zombie procfs record."""
    state = process_state(os.getpid())

    assert state.available, "the current process must expose a procfs record"
    assert not state.exited, "the current process must not appear exited"
    assert state.state not in {None, "Z"}, (
        f"the current process must not be unavailable or zombie, got {state!r}"
    )


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")
def test_child_pipes_report_pending_bytes_and_parent_writer() -> None:
    """A local pipe exposes its unread bytes and this process's writer."""
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"hello")
        pipe = next(pipe for pipe in child_pipes(os.getpid()) if pipe.fd == read_fd)

        assert pipe.pending_bytes == 5, (
            f"the read end must report the queued payload, got {pipe!r}"
        )
        assert write_fd in parent_write_fds(pipe.target), (
            f"the local write end must remain visible for {pipe.target!r}"
        )
        assert read_fd in parent_read_fds(pipe.target), (
            f"the local read end must be reported as readable for {pipe.target!r}"
        )
        assert read_end_pending_bytes(read_fd) == 5, (
            "sampling this process's own read end must report the queued payload"
        )
    finally:
        os.close(read_fd)
        os.close(write_fd)


_EXIT_TIMEOUT_S = 5.0
_REAP_TIMEOUT_S = 5.0


def _await_zombie(pid: int) -> None:
    """Wait until ``pid`` has exited, leaving its zombie in place to observe.

    ``WNOWAIT`` reaps nothing, so the observation of ``"Z"`` is deterministic:
    the kernel publishes the zombie state before it reports the child exited.
    The non-blocking poll keeps a wedged child from hanging the suite past the
    deadline, and the deadline turns that into an explicit failure.
    """
    deadline = time.monotonic() + _EXIT_TIMEOUT_S
    while True:
        info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        if info is not None:
            return
        if time.monotonic() >= deadline:
            pytest.fail(
                f"child {pid} did not reach an exited state within {_EXIT_TIMEOUT_S:g}s"
            )
        time.sleep(0.01)


def _stop_and_reap(child: subprocess.Popen[bytes]) -> None:
    """Kill *child* if it still runs, then reap it within a bound."""
    if child.poll() is None:
        child.kill()
    try:
        child.wait(timeout=_REAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired as timeout:
            pytest.fail(
                f"child {child.pid} was not reaped within "
                f"{_REAP_TIMEOUT_S:g}s: {timeout}"
            )


@contextlib.contextmanager
def _exiting_child() -> cabc.Generator[subprocess.Popen[bytes], None, None]:
    """Own an immediately exiting child and reap it on every exit path."""
    # Spawned rather than forked: forking the multi-threaded test process is
    # deprecated, and the child here needs nothing from its parent's memory.
    # pylint: disable-next=consider-using-with
    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
    )
    try:
        yield child
    finally:
        _stop_and_reap(child)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")
def test_process_state_distinguishes_zombie_from_reaped_child() -> None:
    """A zombie stays observable; a reaped pid is reported as exited and gone."""
    with _exiting_child() as child:
        pid = child.pid
        _await_zombie(pid)

        zombie = process_state(pid)
        assert zombie.available, (
            f"an unreaped child must stay observable, got {zombie!r}"
        )
        assert zombie.state == "Z", (
            f"an unreaped child must report the zombie state, got {zombie!r}"
        )
        assert zombie.exited, "a zombie must be reported as exited"
        assert not child_pipes(pid), (
            f"a zombie holds no descriptors to report, got {child_pipes(pid)!r}"
        )
        returncode = child.wait(timeout=_REAP_TIMEOUT_S)
        assert returncode == 0, (
            f"the exiting child must report success, got {returncode!r}"
        )

    reaped = process_state(pid)
    assert reaped.available, (
        f"a reaped pid must still report an available observation, got {reaped!r}"
    )
    assert reaped.state is None, (
        f"a reaped pid has no procfs record, so it must report no state, got {reaped!r}"
    )
    assert reaped.exited, "a reaped pid has no procfs record and must report exited"
    assert not child_pipes(pid), (
        f"a reaped pid holds no descriptors, got {child_pipes(pid)!r}"
    )


_STOP_AND_REAP_CASES = (
    pytest.param(_stop_and_reap, 4242, id="process-state"),
    pytest.param(_platform_stop_and_reap, 5151, id="live-byte-stream-platform"),
    pytest.param(_stdout_stop_and_reap, 6262, id="native-pipeline-stdout-capture"),
)


@pytest.mark.parametrize(("stop_and_reap", "pid"), _STOP_AND_REAP_CASES)
def test_stop_and_reap_fails_when_both_bounded_waits_expire(
    stop_and_reap: cabc.Callable[[subprocess.Popen[bytes]], None],
    pid: int,
) -> None:
    """An unreaped child is reported, after both kills and bounded waits."""
    child = mock.Mock(spec=subprocess.Popen, pid=pid)
    child.poll.return_value = None
    child.wait.side_effect = subprocess.TimeoutExpired("child", _REAP_TIMEOUT_S)

    with pytest.raises(pytest.fail.Exception) as failure:
        stop_and_reap(typ.cast("subprocess.Popen[bytes]", child))

    assert str(pid) in str(failure.value), (
        f"the failure must name the unreaped child, got {failure.value!s}"
    )
    assert child.mock_calls == [
        mock.call.poll(),
        mock.call.kill(),
        mock.call.wait(timeout=_REAP_TIMEOUT_S),
        mock.call.kill(),
        mock.call.wait(timeout=_REAP_TIMEOUT_S),
    ], f"both bounded waits must be attempted, got {child.mock_calls!r}"


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")
def test_parent_pid_from_stat_reads_the_current_process() -> None:
    """The line procfs publishes for this process names its real parent."""
    stat = pathlib.Path(f"/proc/{os.getpid()}/stat").read_text(encoding="utf-8")

    parent = parent_pid_from_stat(stat)

    assert parent == os.getppid(), (
        f"the parse must report the real parent {os.getppid()}, got {parent!r}"
    )


@pytest.mark.parametrize(
    ("stat", "expected"),
    [
        pytest.param(
            "1234 (a name with spaces) S 99 1 2",
            99,
            id="comm-with-spaces",
        ),
        pytest.param(
            "1234 (foo) bar) S 99 1 2",
            99,
            id="comm-with-a-closing-paren",
        ),
        pytest.param("1234 (short) S", None, id="no-parent-field"),
        pytest.param("1234 (unterminated S 99", None, id="no-delimiter"),
    ],
)
def test_parent_pid_from_stat_parses_awkward_names(
    stat: str,
    expected: int | None,
) -> None:
    """The fields are counted from after the command name, not from the start.

    ``comm`` is parenthesized and may contain spaces and parentheses, so a
    name holding a delimiter would put a from-the-start field count on the
    wrong value. A line too short to carry a parent reports nothing rather
    than raising.
    """
    actual = parent_pid_from_stat(stat)
    assert actual == expected, (
        f"the parse must report {expected!r} for {stat!r}, got {actual!r}"
    )
