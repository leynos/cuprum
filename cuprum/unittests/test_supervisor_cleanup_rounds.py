"""Cleanup-round contracts for the supervised-descendant policy.

The cases pin direct-child-only signalling, the shared graceful
window, and the survivor report an expired forced window produces.
"""

from __future__ import annotations

import errno
import signal

import pytest

from cuprum._supervisor_cleanup import (
    _cleanup,
    _Ledger,
)

# ``signal.SIGKILL`` is Unix-only, and the module's constants and fakes use it
# at import or test time.
if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )


from cuprum.unittests._supervisor_cleanup_support import (
    _COMMAND_PID,
    _COMMAND_STATUS,
    _WORKER_PID,
    _Clock,
    _FakeTree,
    _hooks,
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
