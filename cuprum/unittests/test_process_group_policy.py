"""The opt-in process-group ownership policy, and the spawn it implies.

The policy is two decisions that have to agree: what
:class:`~cuprum.sh.ProcessGroupPolicy` a run is given, and what spawn that
policy asks for. A policy that reached the context but never the spawn would
be a containment claim with nothing behind it, so these tests assert on the
spawn arguments themselves rather than inferring them from teardown behaviour.

The context field is a ``StrEnum``, so both spellings a caller may hold are
covered: the member and the string. Every consumer compares the policy with
``is``, which is why a string that never became a member is a defect rather
than a spelling preference.

The teardown behaviour ownership buys lives in
``test_process_group_ownership.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import logging
import os
import sys
import typing as typ

import pytest

from cuprum import ECHO, _subprocess_context, _wait4_spawn, sh
from cuprum._line_stream import spawn as line_spawn
from cuprum._teardown_policy import _OwnershipFacts, teardown_policy_for
from cuprum.sh import ExecutionContext, ProcessGroupPolicy, RunOutputOptions
from cuprum.unittests._process_group_ownership_support import _posix_only
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    python_command,
    supervised_context,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

pytestmark = _posix_only


def test_owned_policy_is_rejected_where_posix_groups_do_not_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OWN_GROUP`` refuses rather than silently containing nothing.

    The refusal is raised while building the spawn arguments, before any child
    exists, so a caller that asked for containment it cannot have learns that
    from the exception instead of from a descendant that outlived its run.

    ``os.name`` is patched rather than the test being Windows-only: the guard
    is the thing under test, and it must hold regardless of which platform
    happens to be running the suite. The Windows job exercises the same helper
    through its real ``os.name``; this pins the branch deterministically
    everywhere. ``monkeypatch`` is what does the patching so the restore is
    guaranteed rather than left to a ``finally``.
    """
    monkeypatch.setattr(os, "name", "nt")
    with pytest.raises(ValueError, match="POSIX process groups"):
        _subprocess_context._ownership_spawn_kwargs(
            ProcessGroupPolicy.OWN_GROUP,
        )


def test_inherited_policy_spawns_no_new_session() -> None:
    """``INHERIT`` implies no spawn keyword, whatever the platform.

    The default has to stay inert: the policy is opt-in, and a spawn flag that
    slipped into the default path would change process topology for every
    existing caller.
    """
    assert not _subprocess_context._ownership_spawn_kwargs(
        ProcessGroupPolicy.INHERIT
    ), "INHERIT must not alter how a child is spawned"


def test_the_supervised_policy_is_rejected_off_linux(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The supervised guarantee is Linux-only and refuses elsewhere.

    Child subreaping is a Linux facility. Accepting the policy on a platform
    whose supervisor cannot adopt an orphaned worker would deliver the option
    without the guarantee, which is the silent degradation its design rules
    out. The rejection happens while the spawn arguments are built, before any
    child exists.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    with (
        caplog.at_level(logging.WARNING, logger="cuprum._subprocess_context"),
        pytest.raises(
            ValueError,
            match="SUPERVISE_DESCENDANTS requires Linux",
        ),
    ):
        _subprocess_context._ownership_spawn_kwargs(
            ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
        )

    assert "cuprum.supervisor_unavailable" in caplog.text, (
        f"the refusal must be recorded; got {caplog.messages!r}"
    )


@_linux_only
def test_the_supervised_policy_spawns_no_new_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command keeps the supervisor's session; supervision is not isolation.

    A new session would detach the command from the caller's controlling
    terminal without contributing to descendant cleanup: the supervisor adopts
    an orphaned descendant wherever it moved. The joined spawn call is
    recorded directly: the supervisor's own spawn is what the policy alters or
    leaves alone, and a plain ``_ownership_spawn_kwargs`` check would not prove
    that the recorded config carries no new-session request.
    """
    import cuprum._supervisor_spawn as supervisor_spawn

    recorded: list[_wait4_spawn.DirectProcessConfig] = []
    real_spawn = supervisor_spawn.spawn_direct_process

    async def recording_spawn(
        config: _wait4_spawn.DirectProcessConfig,
    ) -> asyncio.subprocess.Process:
        """Record the supervisor's spawn config, then spawn for real."""
        recorded.append(config)
        return await real_spawn(config)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(supervisor_spawn, "spawn_direct_process", recording_spawn)

    async def run_case() -> None:
        """Run one command under the supervised policy."""
        await sh.make(ECHO)("-n", "supervised").run(
            output=RunOutputOptions(capture=True, echo=False),
            context=supervised_context(),
        )

    asyncio.run(run_case())

    assert recorded, "the supervised policy must spawn through the supervisor route"
    assert not recorded[0].start_new_session, (
        "SUPERVISE_DESCENDANTS must not alter how the supervisor is spawned"
    )


def test_a_supervised_policy_string_resolves_to_its_member() -> None:
    """A configured spelling reaches the execution layer as the member it names."""
    context = ExecutionContext(process_group="supervise_descendants")

    assert context.resolved_process_group is (
        ProcessGroupPolicy.SUPERVISE_DESCENDANTS
    ), "the supervised policy must resolve from its string spelling"


def test_unsupported_entry_points_reject_the_supervised_policy() -> None:
    """An entry point that cannot supervise says so before spawning anything.

    The policy is scoped to ``run()`` and ``run_sync()``. A line stream, a
    pipeline, or an owned handle that accepted it would run the command under a
    guarantee it does not implement, so the rejection names the entry point and
    the supported route.
    """
    with pytest.raises(ValueError, match=r"SafeCmd\.lines"):
        _subprocess_context.reject_unsupported_supervision(
            ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
            entry_point="SafeCmd.lines()",
        )

    _subprocess_context.reject_unsupported_supervision(
        ProcessGroupPolicy.OWN_GROUP,
        entry_point="SafeCmd.lines()",
    )


def test_public_entry_points_refuse_before_spawn(tmp_path: Path) -> None:
    """The pipeline, line, and handle routes refuse before any child exists."""
    marker = tmp_path / "ran"
    write = f"open({str(marker)!r}, 'w').write('x')"
    python = python_command("-c", write)
    context = supervised_context()

    async def consume_lines() -> None:
        """Iterate a line stream so its spawn guard runs."""
        async for _line in python.lines(context=context):
            pass

    with pytest.raises(ValueError, match=r"SafeCmd\.lines"):
        asyncio.run(consume_lines())
    with pytest.raises(ValueError, match=r"Pipeline\.run"):
        asyncio.run((python | python).run(context=context))
    with pytest.raises(ValueError, match=r"SafeCmd\.start"):
        asyncio.run(python.start(context=context))

    assert not marker.exists(), "a refused entry point must not spawn the command"


def test_a_host_setup_failure_prevents_the_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A memfd failure is reported before the command can run."""
    if not sys.platform.startswith("linux"):
        pytest.skip("the supervised policy is Linux-only")
    marker = tmp_path / "ran"
    write = f"open({str(marker)!r}, 'w').write('x')"
    monkeypatch.setattr(
        "cuprum._supervisor_spawn.os.memfd_create",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError(errno.ENFILE, "too many open files")
        ),
        raising=False,
    )

    with (
        caplog.at_level(logging.WARNING, logger="cuprum._supervisor_spawn"),
        pytest.raises(OSError, match="too many open files"),
    ):
        asyncio.run(python_command("-c", write).run(context=supervised_context()))

    assert not marker.exists(), "the command must not run without a supervisor"
    assert "cuprum.supervisor_unavailable" in caplog.text, (
        f"the host setup failure must be recorded; got {caplog.messages!r}"
    )


def test_context_defaults_to_the_inherited_policy() -> None:
    """A context states ``INHERIT`` unless the caller says otherwise."""
    assert ExecutionContext().process_group is ProcessGroupPolicy.INHERIT


def test_a_string_policy_resolves_to_the_member_it_names() -> None:
    """A policy spelled as a string reaches the consumers as a member.

    ``ProcessGroupPolicy`` is a ``StrEnum``, so a caller holding the policy as
    a configured string — ``"own_group"`` from a settings file — can pass it
    straight to the context. Every consumer compares with ``is``, so the raw
    string would match no member and quietly select the inherited default
    instead: the spawn would not open a session and teardown would signal the
    direct child alone, with nothing raised to show for it.
    """
    context = ExecutionContext(process_group="own_group")

    assert context.process_group is ProcessGroupPolicy.OWN_GROUP, (
        "a string policy must resolve to the member it names, not fall back "
        "to the default"
    )
    assert context.resolved_process_group is ProcessGroupPolicy.OWN_GROUP, (
        "the narrow view the execution layer reads must be the same member"
    )


def test_a_string_policy_that_names_no_member_is_rejected() -> None:
    """A misspelling fails where it is written rather than containing nothing.

    The alternative is the silent degradation above, which is the one outcome
    the policy's design rules out: accepting a containment request while
    delivering no containment. A near miss such as ``"own-group"`` therefore
    has to raise, and the message has to name what was expected, because the
    caller's next step is to correct the spelling they hold.
    """
    with pytest.raises(ValueError, match="invalid process_group") as excinfo:
        ExecutionContext(process_group="own-group")

    assert "'own-group'" in str(excinfo.value), (
        f"the rejected spelling must be named; got {excinfo.value}"
    )
    assert "own_group" in str(excinfo.value), (
        f"the accepted spellings must be named; got {excinfo.value}"
    )


@dc.dataclass(frozen=True, slots=True)
class _SpawnedArgv:
    """The argv the run handed to the spawn call."""

    argv: tuple[str, ...]
    start_new_session: bool


def _recording_spawn(
    recorded: list[_SpawnedArgv],
) -> cabc.Callable[
    [_wait4_spawn.DirectProcessConfig],
    cabc.Awaitable[asyncio.subprocess.Process],
]:
    """Build a spawn double that records its inputs, then spawns for real.

    The double is a closure over *recorded* so the two tests below share the
    recording without either owning the other's list, and it delegates to the
    real spawn so the recorded call is the production call rather than a
    stub's.

    Returns
    -------
    cabc.Callable
        A drop-in replacement for ``_wait4_spawn.spawn_direct_process``:
        it takes the spawn config and awaits the spawned process.
    """
    real_spawn = _wait4_spawn.spawn_direct_process

    async def recording_spawn(
        config: _wait4_spawn.DirectProcessConfig,
    ) -> asyncio.subprocess.Process:
        """Record the spawn inputs, then spawn for real."""
        recorded.append(_SpawnedArgv(config.argv, config.start_new_session))
        return await real_spawn(config)

    return recording_spawn


def test_owned_policy_spawns_the_child_as_a_session_leader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The policy reaches the spawn call, rather than only the teardown.

    Signalling a group the run does not lead would be a containment claim with
    nothing behind it, so the test asserts on the spawn flag itself instead of
    inferring it from teardown behaviour. The child is a real one so the
    recorded call is the production call, not a stub's.
    """
    recorded: list[_SpawnedArgv] = []
    monkeypatch.setattr(
        _wait4_spawn, "spawn_direct_process", _recording_spawn(recorded)
    )

    async def run_case() -> None:
        """Run one command under the owning policy."""
        cmd = sh.make(ECHO)("-n", "owned")
        await cmd.run(
            output=RunOutputOptions(capture=True, echo=False),
            context=ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP),
        )

    asyncio.run(run_case())

    assert recorded, "the run must have spawned through the recorded call"
    assert recorded[0].start_new_session, (
        "OWN_GROUP must spawn the child as its own session leader"
    )


def test_detached_launch_rejects_the_supervised_policy() -> None:
    """A detached launch refuses the policy instead of silently dropping it.

    The detached path hardcodes ``OWN_GROUP`` and transfers the worker to the
    caller, so accepting a supervision request would deliver neither the
    requested guarantee nor an error.
    """
    command = sh.make(ECHO)("-n", "detached")

    with pytest.raises(ValueError, match=r"launch_detached"):
        command.launch_detached_sync(
            context=ExecutionContext(
                process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS
            )
        )


def test_the_lines_path_rejects_the_supervised_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line stream refuses supervision before spawning, not silently.

    The policy is implemented for the collected ``run()`` paths only. Accepting
    it on a line stream would run the command without the guarantee the caller
    asked for, so the refusal is raised where the line stream would spawn. The
    recorder proves no spawn was attempted before the refusal.
    """
    spawned: list[object] = []

    def refuse_spawn(*args: object, **kwargs: object) -> None:
        """Record a spawn attempt and fail if it is ever reached."""
        spawned.append((args, kwargs))
        pytest.fail("spawn reached")

    monkeypatch.setattr(line_spawn, "_spawn_subprocess", refuse_spawn)

    async def run_case() -> None:
        """Iterate a line stream built under the supervised policy."""
        stream = sh.make(ECHO)("-n", "owned").lines(
            context=ExecutionContext(
                process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS
            )
        )
        async for _event in stream:
            pass

    with pytest.raises(ValueError, match=r"SafeCmd\.lines"):
        asyncio.run(run_case())
    assert not spawned, "the supervised policy must be refused before any spawn"


def test_the_lines_path_spawns_its_child_as_a_session_leader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``SafeCmd.lines()`` carries the policy too, not only ``run()``.

    The two paths reach the spawn through different code — one builds a
    subprocess execution, the other builds a line-stream run — so a policy
    wired into only one of them would leave the other inheriting silently.
    Iterating a line stream is exactly the case ownership matters for, because
    a line consumer is what outlives a descendant that holds the pipe.

    The child is one that ends immediately: the assertion is about the spawn
    arguments, so the run only has to reach the spawn and finish.
    """
    recorded: list[_SpawnedArgv] = []
    monkeypatch.setattr(
        _wait4_spawn, "spawn_direct_process", _recording_spawn(recorded)
    )

    async def run_case() -> None:
        """Iterate one command's lines under the owning policy."""
        cmd = sh.make(ECHO)("-n", "owned")
        stream = cmd.lines(
            output=RunOutputOptions(capture=True, echo=False),
            context=ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP),
        )
        async for _event in stream:
            pass

    asyncio.run(run_case())

    assert recorded, "the run must have spawned through the recorded call"
    assert recorded[0].start_new_session, (
        "OWN_GROUP must spawn a line stream's child as its own session leader"
    )


def test_the_teardown_policy_carries_the_supervision_flag() -> None:
    """A supervised ownership record reaches the teardown policy."""
    policy = teardown_policy_for(
        ExecutionContext(cancel_grace=0.25),
        ownership=_OwnershipFacts(owns_group=False, supervised=True),
    )

    assert policy.supervised, (
        "the supervision flag must survive construction of the teardown policy"
    )
    assert policy.grace_period == pytest.approx(0.25), (
        "the policy must retain the context's cancel grace"
    )
    per_index = policy.for_index(0)
    assert per_index.supervised, (
        "for_index must carry the supervision flag through; a dropped or "
        "swapped flag would leave a supervised run torn down unsupervised"
    )
    assert not per_index.owns_group, (
        "for_index must keep the ownership fact it was given"
    )
