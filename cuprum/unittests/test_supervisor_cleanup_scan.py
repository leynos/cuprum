"""Discovery and scan contracts for the supervised-descendant policy.

The cases pin the per-task child scan, PID-namespace identity, the
recovery a failed scan may take, and the graceful signal a late
adoption still receives.
"""

from __future__ import annotations

import errno
import signal
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

from cuprum._supervisor_cleanup import (
    _cleanup,
    _CleanupHooks,
    _Ledger,
    _require_matching_pid_namespace,
    _scan_children,
    _signal,
)
from cuprum._supervisor_cleanup_round import _CleanupState, _Phase, _signal_round

# ``signal.SIGKILL`` is Unix-only, and the module's constants and fakes use it
# at import or test time.
if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )


from cuprum.unittests._supervisor_cleanup_support import (
    _COMMAND_PID,
    _STRANGER_PID,
    _WORKER_PID,
    _Clock,
    _FakeTree,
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


@pytest.mark.parametrize(
    ("case", "status_text"),
    [
        ("no-nspid-line", "Name:\tpython\nPid:\t1234\n"),
        ("empty-nspid", "Name:\tpython\nNSpid:\n"),
    ],
    ids=["no-nspid-line", "empty-nspid"],
)
def test_an_unverifiable_pid_namespace_is_refused(
    tmp_path: Path,
    case: str,
    status_text: str,
) -> None:
    """A status file without a usable NSpid line cannot be verified.

    A missing line and an empty one both leave the mount's namespace unknown,
    and an unknown namespace is refused rather than assumed safe: the number a
    child list reports could otherwise name an unrelated process.
    """
    status = tmp_path / "self" / "status"
    status.parent.mkdir(parents=True)
    status.write_text(status_text, encoding="ascii")

    with pytest.raises(RuntimeError, match="different PID namespace"):
        _require_matching_pid_namespace(str(tmp_path))


def test_a_missing_status_file_is_refused(tmp_path: Path) -> None:
    """An unreadable status file is refused, not treated as a match."""
    with pytest.raises(RuntimeError, match="cannot read"):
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

    # A deterministic clock: the deadline is reached by the injected sleep
    # rather than by waiting out the real grace on every run.
    clock = _Clock()
    hooks = _CleanupHooks(
        wait4=tree.wait4,
        scan=fail_scan,
        kill=tree.kill,
        clock=clock,
        sleep=clock.sleep,
    )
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

    clock = _Clock()
    hooks = _CleanupHooks(
        wait4=tree.wait4,
        scan=flaky_scan,
        kill=tree.kill,
        clock=clock,
        sleep=clock.sleep,
    )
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
