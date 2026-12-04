"""Platform probes: the Windows rescue path and zombie-aware liveness."""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - starts a real session leader for the reclaim test.
import time
import typing as typ
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers import supervised_scenario as _supervised
from tests.helpers.live_byte_support import _proc_state, has_ended, is_alive

_PORTABLE_SCENARIOS = (
    "prefix_before_input",
    "malformed_split_utf8",
    "large_simultaneous",
    "stalled_then_wait",
    "cancel_while_blocked",
    "close_one_stream",
    "cancel_context_while_output_blocked",
    "cancel_waiter_while_stdin_blocked",
    "repeated_cancellation_during_teardown",
    "stalled_then_resumed",
)

_POSIX_SCENARIOS = (
    # Windows' asyncio named-pipe transport does not surface a pipe closed by
    # a live child as EOF; a plain asyncio probe shows the same. POSIX only.
    "independent_eof",
    "terminate_releases_a_blocked_trailer",
    "descendant_own_group",
    "descendant_inherit",
    # This scenario observes the child's raw PID to prove it was reaped, and
    # the standard library offers no non-signalling liveness probe on Windows.
    "live_failure_stops_held_child",
    "stdin_failure_stops_held_child",
)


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


@pytest.mark.skipif(os.name != "posix", reason="the ps fallback is POSIX-only")
@pytest.mark.timeout(10)
def test_the_ps_fallback_counts_a_zombie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without procfs, the ps state letter still recognizes a zombie."""
    from tests.helpers import process_exit

    monkeypatch.setattr(
        process_exit,
        "process_state",
        lambda _pid: SimpleNamespace(available=False),
    )
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        deadline = time.monotonic() + 5.0
        while not has_ended(pid):
            assert time.monotonic() < deadline, "ps must report the zombie"
            time.sleep(0.02)
    finally:
        os.waitpid(pid, 0)


@pytest.mark.skipif(
    not Path("/proc/self/stat").is_file(),
    reason="the zombie state probe requires procfs",
)
@pytest.mark.timeout(10)
def test_a_zombie_descendant_counts_as_ended() -> None:
    """A zombie has ended for the descendant probe but still answers signal 0."""
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        deadline = time.monotonic() + 5.0
        while _proc_state(pid) != "Z":
            assert time.monotonic() < deadline, "the child must become a zombie"
            time.sleep(0.01)
        assert has_ended(pid), "a zombie must count as ended"
        assert is_alive(pid), "signal zero must still answer for a zombie"
    finally:
        os.waitpid(pid, 0)
