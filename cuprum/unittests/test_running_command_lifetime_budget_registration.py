"""Live-child proof that a failed registration still settles the run.

The external watchdog opens an identity-safe ``pidfd`` when a child or
descendant is recorded. Acquisition can fail for a live process, and this
module forces that failure while real children are running: the started
handle must be settled through its ownership context, and an ``OWN_GROUP``
descendant must be reclaimed with the group. The ``INHERIT`` survivor is the
documented containment limit and is covered by the sibling module.
"""

from __future__ import annotations

import asyncio
import errno
import os
import sys
import typing as typ

import pytest

from cuprum import ExecutionContext, ProcessGroupPolicy
from cuprum.unittests._lifetime_budget_launch_support import _Launch, _start_launch
from cuprum.unittests._running_command_support import _handle, _StubProcess
from cuprum.unittests.test_running_command_lifetime_budget import (
    _BUDGET_S,
    _EXTERNAL_BOUND_S,
    _GRACE_S,
    _PYTHON,
    _SHORT_CHILD,
    _arm_after_ready,
    _child,
    _context,
)
from cuprum.unittests.test_running_command_lifetime_budget_cancellation import (
    _StubCommand,
)
from cuprum.unittests.test_running_command_lifetime_budget_descendants import (
    _DescendantWatch,
    _reclaim_launch,
    _reclaim_marker,
    _record_descendant,
    _wait_for_descendant,
)
from tests.helpers.lifetime_cleanup import (
    ExternalCleanupUnavailableError,
    ExternalWatchdog,
    ReclaimUnconfirmedError,
    pidfds_available,
)
from tests.helpers.live_byte_support import wait_ended
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)
from tests.helpers.timeouts import (
    pipe_holding_child_argv,
    wait_for_pid_file,
    wait_for_process_death,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import SafeCmd

pytestmark = [
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="the lifetime recipe's real-child cases need POSIX signals",
    ),
    pytest.mark.skipif(
        not pidfds_available(),
        reason="ExternalWatchdog requires identity-safe pidfds",
    ),
]


def test_a_failed_child_registration_settles_the_started_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pidfd failure at registration must not leave the started child live."""
    marker = tmp_path / "ready"
    real_open = os.pidfd_open

    def refusing_open(pid: int, *flags: int) -> int:
        """Refuse registration handles while letting asyncio's probe through."""
        if flags:
            return int(real_open(pid, *flags))
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(os, "pidfd_open", refusing_open)
    started: list[int] = []
    with ExternalWatchdog(_EXTERNAL_BOUND_S, context="failed registration") as guard:

        def observer(handle: RunningCommand) -> None:
            """Remember the child, then fail to register it."""
            assert handle.pid is not None, "the child must report a PID"
            started.append(handle.pid)
            guard.record(handle.pid)

        async def run_case() -> None:
            """Fail registration and inspect the settled child."""
            with loop_task_exception_recorder() as loop_messages:
                with pytest.raises(
                    ExternalCleanupUnavailableError, match="cannot open"
                ):
                    await _start_launch(
                        _Launch(
                            _child(_SHORT_CHILD, marker),
                            _context(),
                            observer,
                        )
                    )
                assert started, "the observer must have seen the child"
                wait_for_process_death(started[0])
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())


@pytest.mark.timeout(0)  # the external guard bounds this case, not the suite default
@pytest.mark.parametrize(
    "reclaim_delay",
    [
        pytest.param(0, id="immediate"),
        pytest.param(6, id="delayed-past-first-wait"),
        pytest.param(20, id="delayed-past-ack-timeout"),
    ],
)
def test_a_failed_inherit_descendant_registration_reclaims_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reclaim_delay: int,
) -> None:
    """An INHERIT descendant is reclaimed by its own parent on failure."""
    pid_file = tmp_path / "grandchild.pid"
    real_open = os.pidfd_open
    opened: list[int] = []

    def first_only(pid: int, *flags: int) -> int:
        """Admit one registration handle, then refuse the next."""
        if flags:
            return int(real_open(pid, *flags))
        if opened:
            raise OSError(errno.EMFILE, "too many open files")
        descriptor = int(real_open(pid))
        opened.append(pid)
        return descriptor

    monkeypatch.setattr(os, "pidfd_open", first_only)
    with ExternalWatchdog(60.0, context="failed INHERIT") as guard:

        async def run_case() -> None:
            """Fail descendant registration and inspect the reclaimed child."""
            with loop_task_exception_recorder() as loop_messages:
                handles: list[RunningCommand] = []
                watch = _DescendantWatch(
                    pid_file=pid_file,
                    guard=guard,
                    context="INHERIT",
                    handles=handles,
                    descendants=[],
                    descendant_starts=[],
                    reclaim=True,
                )
                with pytest.raises(
                    ExternalCleanupUnavailableError, match="cannot open"
                ):
                    await _arm_after_ready(
                        _reclaim_launch(
                            watch,
                            _PYTHON(*pipe_holding_child_argv(pid_file)),
                            ExecutionContext(
                                cancel_grace=_GRACE_S,
                                env={"CUPRUM_RECLAIM_DELAY": str(reclaim_delay)},
                            ),
                        ),
                        _record_descendant(watch),
                        _wait_for_descendant,
                        budget=_BUDGET_S,
                    )
                descendant = wait_for_pid_file(pid_file, seconds=5, context="INHERIT")
                assert opened == [handles[0].pid], (
                    "only the direct child's pidfd may have been opened; the "
                    "descendant's registration and fallback retry both failed"
                )
                ack = pid_file.with_name(pid_file.name + ".reclaimed")
                assert ack.exists(), (
                    "the child must acknowledge the reclaim before the parent "
                    "is terminated"
                )
                assert handles, "the direct child must have been recorded"
                direct = handles[0].pid
                assert direct is not None, "the child must report a PID"
                wait_for_process_death(direct)
                wait_for_process_death(descendant, context="INHERIT reclaim")
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())


def test_guard_expiry_waits_for_a_pending_reclaim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard does not kill a parent that is still reclaiming its descendant."""
    pid_file = tmp_path / "guard-reclaim.pid"
    real_open = os.pidfd_open
    opened: list[int] = []

    def first_only(pid: int, *flags: int) -> int:
        """Admit one registration handle, then refuse the next."""
        if flags:
            return int(real_open(pid, *flags))
        if opened:
            raise OSError(errno.EMFILE, "too many open files")
        descriptor = int(real_open(pid))
        opened.append(pid)
        return descriptor

    monkeypatch.setattr(os, "pidfd_open", first_only)
    handles: list[RunningCommand] = []

    async def run_case() -> None:
        """Fail descendant registration while the reclaim is delayed."""
        watch = _DescendantWatch(
            pid_file=pid_file,
            guard=guard,
            context="guard reclaim",
            handles=handles,
            descendants=[],
            descendant_starts=[],
            reclaim=True,
        )
        await _arm_after_ready(
            _reclaim_launch(
                watch,
                _PYTHON(*pipe_holding_child_argv(pid_file)),
                ExecutionContext(
                    cancel_grace=_GRACE_S,
                    env={"CUPRUM_RECLAIM_DELAY": "6"},
                ),
            ),
            _record_descendant(watch),
            _wait_for_descendant,
            budget=_BUDGET_S,
        )

    with (
        pytest.raises(AssertionError, match="external watchdog expired"),
        ExternalWatchdog(3.0, context="guard reclaim") as guard,
    ):
        asyncio.run(run_case())

    descendant = wait_for_pid_file(pid_file, seconds=5, context="guard reclaim")
    assert _reclaim_marker(pid_file).exists(), (
        "the guard must wait for the parent's reclaim acknowledgement"
    )
    assert wait_ended(descendant, 5.0), (
        "the parent must reap its descendant despite the guard expiry"
    )
    assert opened == [handles[0].pid], (
        "only the direct child's pidfd may have been opened"
    )


def test_an_unconfirmed_reclaim_does_not_terminate_the_parent() -> None:
    """A reclaim that cannot be confirmed leaves the parent available."""
    process = _StubProcess()

    async def refusing_ready() -> None:
        """Fail readiness with the reclaim sentinel."""
        await asyncio.sleep(0)
        message = "reclaim unconfirmed"
        raise ReclaimUnconfirmedError(message)

    async def run_case() -> None:
        """Fail readiness with the reclaim sentinel and inspect the stop count."""
        handle = _handle(process)
        with pytest.raises(ReclaimUnconfirmedError):
            await _arm_after_ready(
                _Launch(
                    typ.cast("SafeCmd", _StubCommand(handle)),
                    ExecutionContext(cancel_grace=0.1),
                    None,
                ),
                refusing_ready,
                _wait_for_descendant,
                budget=_BUDGET_S,
            )
        assert process.terminate_calls == 0, (
            "the parent must stay available to finish its reclaim"
        )

    asyncio.run(run_case())


def test_a_failed_descendant_registration_settles_the_owned_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pidfd failure for a descendant still settles the owned group."""
    pid_file = tmp_path / "grandchild.pid"
    real_open = os.pidfd_open
    opened: list[int] = []

    def first_only(pid: int, *flags: int) -> int:
        """Admit one registration handle, then refuse the next."""
        if flags:
            return int(real_open(pid, *flags))
        if opened:
            raise OSError(errno.EMFILE, "too many open files")
        descriptor = int(real_open(pid))
        opened.append(pid)
        return descriptor

    monkeypatch.setattr(os, "pidfd_open", first_only)
    context = ExecutionContext(
        cancel_grace=_GRACE_S,
        process_group=ProcessGroupPolicy.OWN_GROUP,
    )
    with ExternalWatchdog(_EXTERNAL_BOUND_S, context="failed descendant") as guard:

        async def run_case() -> None:
            """Fail descendant registration and inspect the settled group."""
            with loop_task_exception_recorder() as loop_messages:
                handles: list[RunningCommand] = []
                watch = _DescendantWatch(
                    pid_file=pid_file,
                    guard=guard,
                    context="OWN_GROUP",
                    handles=handles,
                    descendants=[],
                    descendant_starts=[],
                    reclaim=False,
                )
                with pytest.raises(
                    ExternalCleanupUnavailableError, match="cannot open"
                ):
                    await _arm_after_ready(
                        _reclaim_launch(
                            watch,
                            _PYTHON(*pipe_holding_child_argv(pid_file)),
                            context,
                        ),
                        _record_descendant(watch),
                        _wait_for_descendant,
                        budget=_BUDGET_S,
                    )
                descendant = wait_for_pid_file(pid_file, seconds=5, context="OWN_GROUP")
                assert handles, "the direct child must have been registered"
                direct = handles[0].pid
                assert direct is not None, "the child must report a PID"
                wait_for_process_death(direct)
                wait_for_process_death(descendant, context="owned-group teardown")
                assert_owned_cleanup(loop_messages)

        asyncio.run(run_case())
