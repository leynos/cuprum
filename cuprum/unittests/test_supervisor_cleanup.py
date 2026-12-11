"""Deterministic checks of the supervisor's identity and cleanup rules.

These cases replace the kernel with a table the test fully controls, so the
properties that matter can be asserted without racing a real process tree:

- the only identifiers ever signalled are those a fresh ``/proc`` scan reports
  as this supervisor's live direct children;
- a process that is not such a child, however plausible its pid, is untouched;
- a child that ignores ``SIGTERM`` is compelled after the shared grace;
- an expired forced window reports survivors instead of looping for ever; and
- a refused signal and a failed reap are reported, not swallowed.

The real-process counterpart lives in
the ``test_supervised_descendants_*`` modules.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import logging
import signal
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

from cuprum import _supervisor_process
from cuprum._supervisor_cleanup import (
    _cleanup,
    _CleanupHooks,
    _Ledger,
    _reap,
    _require_matching_pid_namespace,
    _scan_children,
    _signal,
)
from cuprum._supervisor_cleanup_round import _CleanupState, _Phase, _signal_round
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_process import (
    _log_final,
    terminate_supervised_process,
)
from cuprum._supervisor_protocol import _Failure, _Final, _Usage

# ``signal.SIGKILL`` is Unix-only, and the module's constants and fakes use it
# at import or test time.
if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )

_COMMAND_STATUS = 7 << 8
_TERMINATED_STATUS = signal.SIGKILL
_COMMAND_PID = 4_000_001
_WORKER_PID = 4_000_002
_STRANGER_PID = 4_000_003


@dc.dataclass(slots=True)
class _FakeTree:
    """A child table whose exits, refusals, and clock the test controls."""

    live: set[int]
    statuses: dict[int, int]
    graceful: dict[int, bool]
    kills: list[tuple[int, int]] = dc.field(default_factory=list)
    refusals: dict[int, OSError] = dc.field(default_factory=dict)

    def wait4(self, _pid: int, _options: int) -> tuple[int, int, object]:
        """Return one exited child, then zero, then ``ECHILD``."""
        if self.statuses:
            child = next(iter(self.statuses))
            return child, self.statuses.pop(child), self._usage()
        if self.live:
            return 0, 0, self._usage()
        raise ChildProcessError

    def scan(self) -> tuple[int, ...]:
        """Return the live direct children."""
        return tuple(self.live)

    def kill(self, pid: int, number: int) -> None:
        """Record a signal and apply it unless the test made it unkillable."""
        self.kills.append((pid, number))
        refusal = self.refusals.get(pid)
        if refusal is not None:
            raise refusal
        if number == signal.SIGKILL or self.graceful.get(pid, True):
            self.live.discard(pid)
            self.statuses[pid] = _TERMINATED_STATUS

    @staticmethod
    def _usage() -> object:
        """Return a ``wait4`` usage record."""
        return types.SimpleNamespace(ru_maxrss=10, ru_utime=0.1, ru_stime=0.2)


class _Clock:
    """A monotonic substitute advanced only when cleanup sleeps."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    def sleep(self, _seconds: float) -> None:
        """Advance by a fixed step so the grace window is reached quickly."""
        self.now += 0.3


def _hooks(tree: _FakeTree, clock: _Clock) -> _CleanupHooks:
    """Build cleanup hooks over *tree* and *clock*."""
    return _CleanupHooks(
        wait4=tree.wait4,
        scan=tree.scan,
        kill=tree.kill,
        clock=clock,
        sleep=clock.sleep,
    )


def test_cleanup_signals_only_live_direct_children() -> None:
    """Every signal names a child the scan reported; a stranger is untouched.

    The worker ignores ``SIGTERM``, so the escalation to ``SIGKILL`` is
    exercised. The stranger is a plausible identifier that is never in the
    child set: if cleanup ever signalled it, the recorded kill list would show
    it, and the test asserts both the list and the live set at each delivery.
    """
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={_COMMAND_PID: _COMMAND_STATUS},
        graceful={_WORKER_PID: False},
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    outcome = _cleanup(
        ledger,
        grace=0.5,
        force=False,
        hooks=_hooks(tree, _Clock()),
    )

    assert tree.kills, "cleanup must have signalled the scanned child"
    assert tree.kills[0] == (_WORKER_PID, signal.SIGTERM), (
        f"the first delivery must be graceful; got {tree.kills!r}"
    )
    assert tree.kills[-1] == (_WORKER_PID, signal.SIGKILL), (
        f"the escalation must end with SIGKILL; got {tree.kills!r}"
    )
    assert tree.kills.count((_WORKER_PID, signal.SIGTERM)) == 1, (
        "a surviving child must receive SIGTERM once, not on every poll; got "
        f"{tree.kills!r}"
    )
    assert tree.kills.count((_WORKER_PID, signal.SIGKILL)) == 1, (
        f"the escalation must signal the child once; got {tree.kills!r}"
    )
    assert {pid for pid, _ in tree.kills} == {_WORKER_PID}, (
        "a process that was never a scanned child must never be signalled; "
        f"got {tree.kills!r}"
    )
    assert ledger.status == _COMMAND_STATUS, (
        "the command's own status must be recorded from wait4"
    )
    assert ledger.usage is not None, "the command's usage must be recorded"
    assert outcome.survivors == (), "a settled tree must report no survivors"
    assert not outcome.budget_expired, "a settled tree must not report expiry"
    assert outcome.escalated, (
        "a child that ignored SIGTERM and was SIGKILLed must be reported as escalated"
    )


def test_cleanup_reports_no_escalation_when_children_exit_on_sigterm() -> None:
    """A tree that settles on SIGTERM must not report an escalation."""
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={_COMMAND_PID: _COMMAND_STATUS},
        graceful={},
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    outcome = _cleanup(
        ledger,
        grace=0.5,
        force=False,
        hooks=_hooks(tree, _Clock()),
    )

    assert not outcome.escalated, (
        f"a graceful exit must not be reported as escalation; got {tree.kills!r}"
    )


def test_cleanup_reports_survivors_when_the_forced_window_expires() -> None:
    """A child the forced phase cannot end is reported, not waited on for ever."""
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={},
        graceful={_WORKER_PID: False},
        refusals={_WORKER_PID: PermissionError(errno.EPERM, "refused")},
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    outcome = _cleanup(
        ledger,
        grace=0.0,
        force=True,
        hooks=_hooks(tree, _Clock()),
    )

    assert outcome.budget_expired, (
        "an unreachable child must end the cleanup at the forced deadline"
    )
    assert outcome.survivors == (_WORKER_PID,), (
        f"the survivor must be named; got {outcome.survivors!r}"
    )
    assert outcome.signals_failed == (_WORKER_PID,), (
        f"the refused signal must be reported; got {outcome.signals_failed!r}"
    )


def test_signal_separates_a_gone_child_from_a_refused_one() -> None:
    """``ProcessLookupError`` is the tolerated race; wider errors are reported."""
    gone = _WORKER_PID
    refused = _STRANGER_PID

    def kill(pid: int, _number: int) -> None:
        """Refuse the stranger's delivery and tolerate the gone child."""
        if pid == gone:
            raise ProcessLookupError
        raise PermissionError(errno.EPERM, "refused")

    failures = _signal((gone, refused), signal.SIGTERM, kill=kill)

    assert failures == (refused,), (
        f"only the refused delivery is a failure; got {failures!r}"
    )


def test_matching_pid_namespaces_are_accepted(tmp_path: Path) -> None:
    """A single NSpid entry means procfs is mounted in this namespace."""
    status = tmp_path / "self" / "status"
    status.parent.mkdir(parents=True)
    status.write_text("Name:\tpython\nNSpid:\t1234\n", encoding="ascii")

    _require_matching_pid_namespace(str(tmp_path))


def test_mismatched_pid_namespaces_are_refused(tmp_path: Path) -> None:
    """An ancestor-namespace procfs mount lists more than one NSpid entry."""
    status = tmp_path / "self" / "status"
    status.parent.mkdir(parents=True)
    status.write_text("Name:\tpython\nNSpid:\t1\t1234\n", encoding="ascii")

    with pytest.raises(RuntimeError, match="different PID namespace"):
        _require_matching_pid_namespace(str(tmp_path))


def test_scan_reports_the_union_of_the_per_task_child_lists(
    tmp_path: Path,
) -> None:
    """The scan reports the children each task created, without a stranger."""
    _write_children(tmp_path, 500, (1001, 1002))
    _write_children(tmp_path, 501, (1003,))

    children = _scan_children(str(tmp_path))

    assert set(children) == {1001, 1002, 1003}, (
        f"the scan must union every task's kernel-provided child list; got {children!r}"
    )


def test_scan_skips_a_task_without_a_children_file(tmp_path: Path) -> None:
    """A task that has exited leaves no children file; other tasks still count."""
    _write_children(tmp_path, 500, (1001,))
    (tmp_path / "self" / "task" / "501").mkdir()

    assert _scan_children(str(tmp_path)) == (1001,), (
        "a missing children file must be skipped, not treated as an empty tree"
    )


def test_scan_refuses_a_kernel_without_a_children_list(tmp_path: Path) -> None:
    """A missing children list is a setup failure, not an empty subtree."""
    (tmp_path / "self" / "task" / "500").mkdir(parents=True)

    with pytest.raises(RuntimeError, match="children list"):
        _scan_children(str(tmp_path))


def _write_children(root: Path, tid: int, children: tuple[int, ...]) -> None:
    """Write one task's ``children`` file for the scan test."""
    task = root / "self" / "task" / str(tid)
    task.mkdir(parents=True, exist_ok=True)
    (task / "children").write_text(
        " ".join(str(pid) for pid in children),
        encoding="ascii",
    )


def test_a_scan_failure_stops_the_command_and_reports_expiry() -> None:
    """A failed child-list read must compel the command and keep retrying."""
    tree = _FakeTree(live={_COMMAND_PID}, statuses={}, graceful={})

    def fail_scan() -> tuple[int, ...]:
        """Refuse the child-list read as a descriptor-exhaustion failure."""
        raise OSError(errno.ENFILE, "too many open files")

    hooks = _CleanupHooks(wait4=tree.wait4, scan=fail_scan, kill=tree.kill)
    ledger = _Ledger(command_pid=_COMMAND_PID)

    outcome = _cleanup(ledger, grace=1.0, force=False, hooks=hooks)

    assert tree.kills == [(_COMMAND_PID, signal.SIGKILL)], (
        f"the command must be compelled when discovery fails; got {tree.kills!r}"
    )
    assert outcome.escalated, "the fallback signal must report an escalation"
    assert outcome.budget_expired, (
        "a discovery failure that never clears must report an expired budget"
    )


def test_a_recovered_scan_ends_cleanup_without_expiry() -> None:
    """A transient discovery failure that recovers must not report expiry."""
    tree = _FakeTree(live={_COMMAND_PID}, statuses={}, graceful={})
    calls: list[int] = []

    def flaky_scan() -> tuple[int, ...]:
        """Fail once, then report that the subtree is empty."""
        calls.append(1)
        if len(calls) == 1:
            raise OSError(errno.ENFILE, "too many open files")
        return ()

    hooks = _CleanupHooks(wait4=tree.wait4, scan=flaky_scan, kill=tree.kill)
    ledger = _Ledger(command_pid=_COMMAND_PID)

    outcome = _cleanup(ledger, grace=1.0, force=False, hooks=hooks)

    assert len(calls) == 2, (
        f"cleanup must retry discovery after a failure; got {len(calls)} calls"
    )
    assert not outcome.budget_expired, (
        "recovered discovery must clear the earlier failure, not wait out the deadline"
    )


def test_an_adopted_child_receives_graceful_termination_first() -> None:
    """A child discovered after the shared grace still gets its own SIGTERM."""
    state = _CleanupState()
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={},
        graceful={_WORKER_PID: False},
    )
    hooks = _CleanupHooks(scan=tree.scan, kill=tree.kill)
    phase = _Phase(now=10.0, graceful_until=1.0)

    _signal_round(state, (_WORKER_PID,), phase, hooks)

    assert tree.kills == [(_WORKER_PID, signal.SIGTERM)], (
        f"the first delivery must be graceful; got {tree.kills!r}"
    )
    assert not state.escalated, "a first SIGTERM is not an escalation"

    _signal_round(state, (_WORKER_PID,), phase, hooks)

    assert tree.kills[-1] == (_WORKER_PID, signal.SIGKILL), (
        f"a child that already had SIGTERM must be compelled; got {tree.kills!r}"
    )
    assert state.escalated, "the SIGKILL must be recorded as an escalation"


def test_an_empty_scan_while_wait4_reports_children_is_not_success() -> None:
    """An omitted child must not turn an unsettled wait into success."""
    clock = _Clock()

    def wait4(_pid: int, _options: int) -> tuple[int, int, object]:
        """Report that a live child remains."""
        return (
            0,
            0,
            types.SimpleNamespace(
                ru_maxrss=10,
                ru_utime=0.1,
                ru_stime=0.2,
            ),
        )

    hooks = _CleanupHooks(
        wait4=wait4,
        scan=lambda: (),
        kill=lambda _pid, _number: None,
        clock=clock,
        sleep=clock.sleep,
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    outcome = _cleanup(ledger, grace=0.5, force=False, hooks=hooks)

    assert outcome.budget_expired, (
        "an empty scan after wait4 reported children must wait for the "
        "deadline, not report success"
    )


def test_reap_records_the_command_once_and_reports_no_children() -> None:
    """The command's status and usage are taken once; an empty table ends the reap."""
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={_COMMAND_PID: _COMMAND_STATUS},
        graceful={},
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    assert _reap(ledger, wait4=tree.wait4), (
        "a wait4 that ends with pid 0 must report that a live child remains"
    )
    tree.live.clear()
    assert not _reap(ledger, wait4=tree.wait4), (
        "ChildProcessError must report that no child remains"
    )
    assert ledger.status == _COMMAND_STATUS, "the command status must be recorded"
    assert ledger.usage is not None, "the command usage must be recorded"
    assert ledger.usage.max_rss_bytes == 10 * 1024, (
        "Linux ru_maxrss is KiB and the protocol normalizes it to bytes; got "
        f"{ledger.usage.max_rss_bytes!r}"
    )


def test_a_spawn_failure_keeps_the_kernel_error() -> None:
    """A missing command is still ``FileNotFoundError`` to the caller."""
    failure = _Failure(
        stage="spawn",
        errno=errno.ENOENT,
        message="missing",
    )

    with pytest.raises(FileNotFoundError) as excinfo:
        _raise_failure(failure, ("/no/such/command",))

    assert excinfo.value.filename == "/no/such/command", (
        "the error must name the command that could not be created"
    )


def test_a_permission_failure_keeps_its_error_class() -> None:
    """An executable the kernel refuses is still ``PermissionError``."""
    failure = _Failure(
        stage="spawn",
        errno=errno.EACCES,
        message="refused",
    )

    with pytest.raises(PermissionError):
        _raise_failure(failure, ("/no/such/command",))


def test_a_supervisor_setup_failure_names_the_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A subreaper or protocol failure is a supervision failure, not an errno."""
    failure = _Failure(
        stage="subreaper",
        errno=None,
        message="operation not permitted",
    )

    with pytest.raises(RuntimeError, match="subreaper"):
        _raise_failure(failure, ("/bin/true",))

    assert "cuprum.supervisor_unavailable" in caplog.text, (
        f"a setup refusal must be recorded; got {caplog.messages!r}"
    )


def test_an_incomplete_cleanup_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A final record that names survivors is logged rather than treated as success."""
    final = _Final(
        status=0,
        exit_code=0,
        usage=_Usage(4096, 0.1, 0.2),
        survivors=(9_001,),
        signals_failed=(9_002,),
        reap_failures=(9_003,),
        budget_expired=True,
        elapsed_s=1.25,
    )

    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        _log_final(4_000_004, final, 0)

    assert "cuprum.supervised_cleanup_incomplete" in caplog.text, (
        f"a cleanup that left descendants must be reported; got {caplog.messages!r}"
    )
    assert "9001" in caplog.text, (
        f"the record must name the survivor; got {caplog.messages!r}"
    )
    assert "4000004" in caplog.text, (
        f"the record must name the command; got {caplog.messages!r}"
    )


def test_a_missing_final_record_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that sends no final record is distinguished from a clean run."""
    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        _log_final(4_000_005, None, -signal.SIGKILL)

    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"the missing record must be reported; got {caplog.messages!r}"
    )
    assert "-9" in caplog.text, (
        "the record must name the supervisor status it observed; got "
        f"{caplog.messages!r}"
    )


class _StuckProcess:
    """A process double whose wait never completes."""

    pid = 4_000_006
    returncode: int | None = None

    def __init__(self) -> None:
        """Record the signals the teardown attempted."""
        self.terminated = False
        self.killed = False
        self.hard_killed = False

    def terminate(self) -> None:
        """Record the graceful request."""
        self.terminated = True

    def kill(self) -> None:
        """Record the forced request."""
        self.killed = True

    def hard_kill(self) -> None:
        """Record the last-resort kill of the supervisor itself."""
        self.hard_killed = True

    async def wait(self) -> int:
        """Never complete, so the bounded waits must expire."""
        await asyncio.sleep(3600)
        return 0


def test_an_allowance_expiry_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that outlives its allowance is force-killed and reported."""
    process = _StuckProcess()

    async def run_case() -> bool:
        """Run the teardown against a process that never settles."""
        return await terminate_supervised_process(
            typ.cast("asyncio.subprocess.Process", process),
            0.0,
        )

    monkeypatch.setattr(_supervisor_process, "_SUPERVISED_CLEANUP_ALLOWANCE_S", 0.01)
    monkeypatch.setattr(_supervisor_process, "_FORCED_EXIT_WAIT_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        settled = asyncio.run(run_case())

    assert not settled, "a process that never settles cannot report success"
    assert process.terminated, "the teardown must request the graceful phase"
    assert process.killed, "the expired allowance must request the forced phase"
    assert process.hard_killed, "the final expiry must kill the supervisor itself"
    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        f"the expired allowance must be reported; got {caplog.messages!r}"
    )
