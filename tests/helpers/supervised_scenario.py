"""Run one live-byte scenario in a separate, externally bounded interpreter.

A live stream test can hang in ways a unit test cannot observe: a consumer
stalled against backpressure, a drain waiting on a pipe a descendant holds
open, or a settlement that never reaps. Bounding such a scenario with
``pytest-timeout`` alone would abandon the child processes it started, because
the timeout cancels the test but does not own the session those processes
formed.

The supervisor here runs each scenario as its own process in a new session, so
a timeout can kill the scenario's process group rather than only the direct
child. On POSIX that is ``killpg`` over that group, plus any group the scenario
published for an ``OWN_GROUP`` run; a descendant that moved itself into another
group of the same session is outside that reach. On Windows it kills the
process tree with ``taskkill /T``, falling back to a PowerShell walk and a
direct root kill. The scenario reports success
by exiting zero, so a rescued timeout is a failure rather than a pass.

The helper deliberately returns its result instead of asserting: it lives
outside the test-only trees, and the calling ``test_*.py`` module owns the
assertions and their diagnostics.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs the repository's own scenario module.
import sys
import tempfile
from pathlib import Path

__all__ = ["ROOT", "ScenarioResult", "run_scenario"]

#: The repository root, two levels above ``tests/helpers``.
ROOT = Path(__file__).resolve().parents[2]

#: The scenario module the supervisor runs in the child interpreter.
_SCENARIO_MODULE = "tests.helpers.live_byte_scenarios"
#: The directory a scenario may use to publish a process group for reclaim.
_SCENARIO_DIR_ENV = "CUPRUM_LIVE_SCENARIO_DIR"
#: How long the rescue waits for the killed scenario's pipes to reach EOF.
_COLLECT_AFTER_KILL_S = 10.0
#: How long the rescue waits to reap a killed root before abandoning it.
_REAP_AFTER_KILL_S = 5.0
#: Processes whose pipes outlived the rescue, retained so their reader threads
#: and streams are never closed on the supervisor's thread.
_ABANDONED_PROCESSES: list[subprocess.Popen[str]] = []


@dc.dataclass(frozen=True, slots=True)
class ScenarioResult:
    """One supervised scenario's exit and captured output."""

    name: str
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    collection_abandoned: bool = False

    @property
    def ok(self) -> bool:
        """Whether the scenario exited zero before its deadline.

        Returns
        -------
        bool
            ``True`` only for a completed, successful run.
        """
        return not self.timed_out and self.returncode == 0


def run_scenario(
    name: str,
    *,
    timeout: float = 20.0,
    env: dict[str, str] | None = None,
    module: str | None = None,
) -> ScenarioResult:
    """Run scenario *name* under a hard deadline, in its own session where one exists.

    Parameters
    ----------
    name : str
        The scenario name the child module dispatches.
    timeout : float, default=20.0
        Seconds the scenario may run before the supervisor signals every
        process group it can reach.
    env : dict[str, str] | None, default=None
        Extra environment entries for the scenario process.
    module : str | None, default=None
        The module the child interpreter runs. ``None`` uses
        ``_SCENARIO_MODULE``, resolved here rather than captured as a default
        argument, so a caller can still redirect the module by patching the
        global. A suite with a different subject names its own module so that
        one supervisor still owns the session and the deadline.

    Returns
    -------
    ScenarioResult
        The exit code, captured streams, and whether the deadline fired.
    """
    scenario_module = _SCENARIO_MODULE if module is None else module
    command = [sys.executable, "-m", scenario_module, name]
    session = {"start_new_session": True} if os.name == "posix" else {}
    with tempfile.TemporaryDirectory(prefix="cuprum-live-supervisor-") as marker_dir:
        child_env = dict(os.environ)
        child_env[_SCENARIO_DIR_ENV] = marker_dir
        if env is not None:
            child_env.update(env)
        # The rescue path must keep an abandoned process's pipes open, so the
        # lifecycle is explicit rather than delegated to a context manager.
        # pylint: disable-next=consider-using-with
        process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell
            command,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
            **session,
        )
        return _await_with_rescue(process, name, timeout, Path(marker_dir))


def _await_with_rescue(
    process: subprocess.Popen[str],
    name: str,
    timeout: float,
    marker_dir: Path,
) -> ScenarioResult:
    """Collect a scenario's output, rescuing its session on expiry or cancel."""
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_session(process)
        _reclaim_owned_group(marker_dir)
        stdout, stderr, abandoned = _collect_after_kill(process)
        return ScenarioResult(
            name,
            process.returncode or -1,
            stdout,
            stderr,
            timed_out=True,
            collection_abandoned=abandoned,
        )
    except BaseException as interrupted:
        # A cancellation or interpreter exit must not leave the scenario's
        # reachable process groups running. The rescue is the deadline's, and
        # its own failure cannot replace the error already unwinding.
        try:
            _kill_session(process)
            _reclaim_owned_group(marker_dir)
            _stdout, _stderr, abandoned = _collect_after_kill(process)
            if not abandoned:
                _close_after_collection(process)
        except Exception as cleanup_error:  # ruff: ignore[blind-except] - the original exception is the outcome
            interrupted.add_note(f"scenario cleanup raised {cleanup_error!r}")
        raise
    _close_after_collection(process)
    return ScenarioResult(name, process.returncode, stdout, stderr, timed_out=False)


def _collect_after_kill(
    process: subprocess.Popen[str],
) -> tuple[str, str, bool]:
    """Collect a rescued scenario's output, giving up when its pipes stay open.

    A descendant that left the killed group can keep a pipe's write end open,
    so waiting for end-of-file without a bound would hang the supervisor past
    the deadline it exists to enforce. When the bound expires the collection is
    abandoned and the caller still reports a timed-out scenario.

    Returns
    -------
    tuple[str, str, bool]
        The captured output and whether collection was abandoned.
    """
    try:
        stdout, stderr = process.communicate(timeout=_COLLECT_AFTER_KILL_S)
    except subprocess.TimeoutExpired:
        process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=_REAP_AFTER_KILL_S)
        # A timed-out communicate leaves reader threads that may still hold
        # the streams' buffered-I/O locks, so closing them here can deadlock
        # the supervisor on Windows. The process is retained instead and the
        # daemon readers end with it; the killed root is already reaped.
        _ABANDONED_PROCESSES.append(process)
        return "", "", True
    return stdout, stderr, False


def _close_after_collection(process: subprocess.Popen[str]) -> None:
    """Close a collected scenario's pipes and reap its process."""
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()
    process.wait()


def _windows_tree_kill_argv(pid: int) -> list[str]:
    """Return the ``taskkill`` argv that terminates *pid* and its descendants."""
    return ["taskkill", "/T", "/F", "/PID", str(pid)]


def _windows_powershell_kill_argv(pid: int) -> list[str]:
    """Return a PowerShell argv that stops *pid*'s descendants recursively."""
    script = (
        "function Stop-Descendants($id) { "
        'Get-CimInstance Win32_Process -Filter "ParentProcessId=$id" | '
        "ForEach-Object { Stop-Descendants $_.ProcessId; "
        "Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue "
        "} }; "
        f"Stop-Descendants {pid}"
    )
    return [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        script,
    ]


def _run_tree_kill(argv: list[str], *, timeout: float = 15.0) -> bool:
    """Run one tree-kill command and report whether it succeeded."""
    try:
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell
            argv,
            check=False,
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _kill_process_tree(process: subprocess.Popen[str]) -> None:
    """Terminate a Windows scenario and its descendants, then reap the root.

    Windows does not terminate a child when its parent exits, and the scenario
    interpreter may have started a 30-second child of its own. ``taskkill /T``
    reaches that child; a PowerShell walk stops them by parent id when
    ``taskkill`` refuses; the direct process is killed and reaped either way.
    """
    if _run_tree_kill(_windows_tree_kill_argv(process.pid)):
        # taskkill /T includes the scenario root.
        pass
    else:
        # The PowerShell walk stops descendants only, so the root is stopped
        # here rather than left to the outer watchdog.
        _run_tree_kill(_windows_powershell_kill_argv(process.pid))
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _kill_session(
    process: subprocess.Popen[str],
    *,
    platform: str = os.name,
) -> None:
    """Kill what the platform lets the supervisor reach for a rescued scenario.

    On POSIX this signals the scenario's process group; a group the scenario
    published for an ``OWN_GROUP`` run is reclaimed separately by
    :func:`_reclaim_owned_group`, and a descendant that moved itself into
    another group of the same session is outside this reach. On Windows it
    kills the process tree, which likewise cannot reach a process that left
    the tree.
    """
    if platform == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        return
    _kill_process_tree(process)


def _reclaim_owned_group(marker_dir: Path) -> None:
    """Kill a process group the scenario created outside its own session.

    A scenario that exercises ``OWN_GROUP`` makes its child the leader of a new
    session, which the supervisor's process-group kill cannot reach. The scenario
    publishes that group's identifier in the marker directory before it waits,
    so a rescued timeout does not leave the group running.
    """
    marker = marker_dir / "owned-group.pid"
    if os.name != "posix" or not marker.is_file():
        return
    text = marker.read_text(encoding="utf-8").strip()
    if not text.isdigit():
        return
    try:
        os.killpg(int(text), signal.SIGKILL)
    except ProcessLookupError:
        return
