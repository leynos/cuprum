"""Platform probes: the Windows rescue path and zombie-aware liveness."""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed interpreter argv for process-state probes.
import sys
import time
import typing as typ
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from tests.helpers import supervised_scenario as _supervised
from tests.helpers.live_byte_support import (
    _proc_state,
    has_ended,
    is_alive,
    wait_ended,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _tree_process(calls: list[object]) -> subprocess.Popen[str]:
    """Return a process double that records its own kill and wait."""

    class _TreeProcess:
        """A process double that records its own kill and wait."""

        pid = 4242

        def kill(self) -> None:
            """Record a direct kill."""
            calls.append("killed")

        def wait(self, timeout: float | None = None) -> int:
            """Record the reap and report success."""
            calls.append(("waited", timeout))
            return 0

    return typ.cast("subprocess.Popen[str]", _TreeProcess())


@pytest.mark.timeout(10)
def test_the_windows_rescue_kills_the_scenario_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rescued Windows scenario is terminated with its descendants."""
    calls: list[typ.Any] = []

    def fake_run(
        argv: list[str],
        *,
        check: bool,
        capture_output: bool,
        timeout: float,
    ) -> object:
        """Record the tree-kill invocation and report success."""
        calls.append(("run", argv[0], check, capture_output, timeout))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    _supervised._kill_session(_tree_process(calls), platform="nt")
    assert calls == [
        ("run", "taskkill", False, True, 15.0),
        ("waited", 10),
    ], f"the Windows rescue must terminate the tree, got {calls!r}"


@pytest.mark.timeout(10)
def test_the_windows_rescue_uses_powershell_when_taskkill_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero taskkill status falls through to the PowerShell walk."""
    calls: list[typ.Any] = []

    def fake_run(
        argv: list[str],
        *,
        check: bool,
        capture_output: bool,
        timeout: float,
    ) -> object:
        """Fail taskkill and succeed for PowerShell."""
        calls.append(("run", argv[0], timeout))
        return SimpleNamespace(returncode=0 if argv[0] == "powershell" else 1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    _supervised._kill_session(_tree_process(calls), platform="nt")
    assert calls == [
        ("run", "taskkill", 15.0),
        ("run", "powershell", 15.0),
        "killed",
        ("waited", 10),
    ], f"a refused taskkill must stop descendants and the root, got {calls!r}"


@pytest.mark.timeout(10)
def test_the_windows_rescue_falls_back_to_the_direct_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two failed tree kills still kill and reap the scenario process."""
    calls: list[typ.Any] = []

    def missing_tree_kill(*_args: object, **_kwargs: object) -> object:
        """Report that no tree-kill tool is available."""
        message = "tree kill is unavailable"
        raise FileNotFoundError(message)

    monkeypatch.setattr(subprocess, "run", missing_tree_kill)
    _supervised._kill_session(_tree_process(calls), platform="nt")
    assert calls == ["killed", ("waited", 10)], (
        f"the fallback must kill and reap the direct child, got {calls!r}"
    )


@pytest.mark.timeout(10)
def test_a_rescued_scenario_abandons_collection_when_pipes_stay_open() -> None:
    """A pipe held open past the bound cannot hold the supervisor open."""
    calls: list[typ.Any] = []

    class _StuckProcess:
        """A process double whose pipes never reach end of file."""

        def communicate(self, timeout: float | None = None) -> object:
            """Fail the bounded collection."""
            calls.append(("communicate", timeout))
            raise subprocess.TimeoutExpired("scenario", timeout or 0.0)

        def kill(self) -> None:
            """Record the forced stop."""
            calls.append("killed")

        def wait(self, timeout: float | None = None) -> int:
            """Record the reap of the killed root."""
            calls.append(("waited", timeout))
            return 0

    process = typ.cast("subprocess.Popen[str]", _StuckProcess())
    stdout, stderr, abandoned = _supervised._collect_after_kill(process)
    assert (stdout, stderr, abandoned) == ("", "", True), (
        f"an unclosed pipe must abandon collection, got {(stdout, stderr, abandoned)!r}"
    )
    assert calls == [
        ("communicate", _supervised._COLLECT_AFTER_KILL_S),
        "killed",
        ("waited", _supervised._REAP_AFTER_KILL_S),
    ], f"the bound must be passed, the child killed and reaped, got {calls!r}"
    assert process in _supervised._ABANDONED_PROCESSES, (
        "an abandoned process must be retained so its streams are never closed"
    )
    _supervised._ABANDONED_PROCESSES.remove(process)


@pytest.mark.timeout(10)
def test_a_rescued_scenario_collects_output_that_does_close() -> None:
    """A scenario whose pipes close within the bound reports its output."""
    calls: list[typ.Any] = []

    class _ClosingProcess:
        """A process double whose pipes reach end of file."""

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            """Return the captured output."""
            calls.append(("communicate", timeout))
            return "out", "err"

    stdout, stderr, abandoned = _supervised._collect_after_kill(
        typ.cast("subprocess.Popen[str]", _ClosingProcess())
    )
    assert (stdout, stderr, abandoned) == ("out", "err", False), (
        f"closed pipes must collect normally, got {(stdout, stderr, abandoned)!r}"
    )
    assert calls == [("communicate", _supervised._COLLECT_AFTER_KILL_S)], (
        f"the collection must be bounded, got {calls!r}"
    )


def _interrupted_rescue(
    monkeypatch: pytest.MonkeyPatch,
    *,
    abandoned: bool,
) -> list[typ.Any]:
    """Interrupt a supervision and return the rescue calls it made."""
    calls: list[typ.Any] = []

    class _InterruptedProcess:
        """A process double whose collection is interrupted."""

        def communicate(self, timeout: float | None = None) -> object:
            """Report the interruption before collecting anything."""
            calls.append(("communicate", timeout))
            raise KeyboardInterrupt

    process = typ.cast("subprocess.Popen[str]", _InterruptedProcess())
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        _supervised,
        "_kill_session",
        lambda _process: calls.append("killed"),
    )
    monkeypatch.setattr(
        _supervised,
        "_reclaim_owned_group",
        lambda _marker_dir: calls.append("reclaimed"),
    )

    def collect(_process: object) -> tuple[str, str, bool]:
        """Report the collection outcome the case asks for."""
        calls.append("collected")
        return "", "", abandoned

    monkeypatch.setattr(_supervised, "_collect_after_kill", collect)
    monkeypatch.setattr(
        _supervised,
        "_close_after_collection",
        lambda _process: calls.append("closed"),
    )
    with pytest.raises(KeyboardInterrupt):
        _supervised.run_scenario("interrupted")
    return calls


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("abandoned", "expected"),
    [
        pytest.param(
            False,
            [
                ("communicate", 20.0),
                "killed",
                "reclaimed",
                "collected",
                "closed",
            ],
            id="collected",
        ),
        pytest.param(
            True,
            [
                ("communicate", 20.0),
                "killed",
                "reclaimed",
                "collected",
            ],
            id="abandoned",
        ),
    ],
)
def test_an_interrupted_supervision_rescues_the_session(
    monkeypatch: pytest.MonkeyPatch,
    abandoned: bool,
    expected: list[typ.Any],
) -> None:
    """An interruption rescues the session and never closes abandoned pipes."""
    calls = _interrupted_rescue(monkeypatch, abandoned=abandoned)
    assert calls == expected, (
        f"an interruption must rescue the session (abandoned={abandoned}), "
        f"got {calls!r}"
    )


@pytest.mark.skipif(os.name != "nt", reason="the orphan-pipe deadlock is Windows-only")
@pytest.mark.timeout(60)
def test_a_rescued_scenario_with_an_orphaned_pipe_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rescue returns while an orphan outside the tree holds stdout open.

    The scenario spawns an intermediary that spawns a grandchild inheriting
    the captured stdout, then exits. The grandchild is outside the scenario's
    process tree, so the Windows tree kill cannot reach it and the pipe stays
    open until the grandchild finishes. The test proves the supervisor returns
    with the collection abandoned instead of blocking on that pipe. The
    grandchild's own fixed sleep ends it, because Windows offers no way to
    kill a reparented process without a job object.
    """
    monkeypatch.setattr(
        _supervised,
        "_SCENARIO_MODULE",
        "tests.helpers.live_byte_orphan_scenario",
    )
    result = _supervised.run_scenario("orphan", timeout=2.0)
    assert result.timed_out, "the orphan scenario must be rescued at its deadline"
    assert result.collection_abandoned, (
        "the orphan holds stdout open, so collection must be abandoned"
    )
    assert result.ok is False, "a rescued scenario must never report success"


_EXIT_TIMEOUT_S = 5.0
_REAP_TIMEOUT_S = 5.0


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


@pytest.fixture
def exiting_child() -> cabc.Iterator[subprocess.Popen[bytes]]:
    """Yield a child that exits at once, reaping it when the test ends."""
    # The child must stay unreaped so the probes can observe its zombie state,
    # so its lifecycle is owned explicitly rather than by a context manager.
    # pylint: disable-next=consider-using-with
    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield child
    finally:
        _stop_and_reap(child)


@pytest.mark.skipif(os.name != "posix", reason="the ps fallback is POSIX-only")
@pytest.mark.timeout(10)
def test_the_ps_fallback_counts_a_zombie(
    monkeypatch: pytest.MonkeyPatch,
    exiting_child: subprocess.Popen[bytes],
) -> None:
    """Without procfs, the ps state letter still recognizes a zombie."""
    from tests.helpers import process_exit

    monkeypatch.setattr(
        process_exit,
        "process_state",
        lambda _pid: SimpleNamespace(available=False),
    )
    assert wait_ended(exiting_child.pid, _EXIT_TIMEOUT_S), (
        "ps must report the unreaped child as ended"
    )
    assert is_alive(exiting_child.pid), (
        "the ended child must still answer signal zero, proving it is a zombie"
    )


@pytest.mark.skipif(
    not Path("/proc/self/stat").is_file(),
    reason="the zombie state probe requires procfs",
)
@pytest.mark.timeout(10)
def test_a_zombie_descendant_counts_as_ended(
    exiting_child: subprocess.Popen[bytes],
) -> None:
    """A zombie has ended for the descendant probe but still answers signal 0."""
    pid = exiting_child.pid
    deadline = time.monotonic() + _EXIT_TIMEOUT_S
    while _proc_state(pid) != "Z":
        assert time.monotonic() < deadline, "the child must become a zombie"
        time.sleep(0.01)
    assert has_ended(pid), "a zombie must count as ended"
    assert is_alive(pid), "signal zero must still answer for a zombie"


def test_stop_and_reap_reports_a_child_it_cannot_reap() -> None:
    """An unreaped child fails the test after both kills and bounded waits."""
    child = mock.Mock(spec=subprocess.Popen, pid=5151)
    child.poll.return_value = None
    child.wait.side_effect = subprocess.TimeoutExpired("child", _REAP_TIMEOUT_S)

    with pytest.raises(pytest.fail.Exception) as failure:
        _stop_and_reap(typ.cast("subprocess.Popen[bytes]", child))

    assert "5151" in str(failure.value), (
        f"the failure must name the unreaped child, got {failure.value!s}"
    )
    assert child.mock_calls == [
        mock.call.poll(),
        mock.call.kill(),
        mock.call.wait(timeout=_REAP_TIMEOUT_S),
        mock.call.kill(),
        mock.call.wait(timeout=_REAP_TIMEOUT_S),
    ], f"both bounded waits must be attempted, got {child.mock_calls!r}"
