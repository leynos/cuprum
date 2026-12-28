"""Spawning the direct-command POSIX child this run will reap itself.

Split from ``cuprum._wait4_process`` so that module holds the handle and the
single ``wait4`` call it owns, and this one holds the spawn and the fallbacks
around it. The seam is a lifetime boundary: the handle in that module exists
from ``Popen`` until the child's status is published, while everything here
runs before that object has any pipes attached — or, for the resource
fallbacks, before and after it exists at all.

Two spawn routes are offered rather than one because the ``wait4`` route is not
available everywhere. :func:`spawn_direct_process` chooses between them on
:func:`~cuprum._rusage.wait4_resource_measurement_available`, and the resource
helpers in the sibling module answer consistently with that choice: a platform
that cannot measure a child's own usage reports the aggregate
``RUSAGE_CHILDREN`` delta instead, or nothing.

The cleanup after a failed attachment goes through the run's shared teardown
rather than a bare ``kill``. The child is created before its pipes are, so a
failure there has to dispose of a live process that may already lead a group —
a shell that forked before the attachment failed — and that disposal has to
survive a cancellation arriving on it, or the child is left un-reaped.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - this isolated spawn seam builds the child from a validated argv.
import typing as typ

from cuprum._constants import STDERR_STREAM, STDIN_STREAM, STDOUT_STREAM, PipeStream
from cuprum._process_lifecycle import _shielded_cleanup, _terminate_all_shielded
from cuprum._process_owner_seams import _ResourceUsageOwner
from cuprum._rusage import (
    ChildResourceUsage,
    _ChildRusageSnapshot,
    capture_child_rusage,
    child_rusage_delta,
    wait4_resource_measurement_available,
)
from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
)
from cuprum._supervisor_errors import (
    _FORCED_EXIT_WAIT_S,
    _SUPERVISED_CLEANUP_ALLOWANCE_S,
)
from cuprum._supervisor_protocol import encode_terminate
from cuprum._teardown_policy import _TeardownPolicy
from cuprum._wait4_process import _Wait4Process

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation


@dc.dataclass(frozen=True, slots=True)
class DirectProcessConfig:
    """The direct-child spawn inputs shared by asyncio and ``wait4`` paths.

    ``start_new_session`` is carried here rather than passed to
    :func:`spawn_direct_process` as a keyword because both downstream spawn
    routes — :func:`_spawn_popen` and ``asyncio.create_subprocess_exec`` —
    accept it, and a single field keeps the two routes from drifting apart on
    the ownership policy.

    *pipes* names the streams cuprum holds a parent-side pipe for, and it is
    carried separately from the three stdio values because that value cannot
    express it: by the time it reaches the spawn layer a non-consuming pipe has
    been folded down to ``DEVNULL``, and ``Popen`` leaves ``stdout`` and
    ``stderr`` as ``None`` for ``DEVNULL`` just as it does for a borrowed
    descriptor, so neither the child object nor the value distinguishes the two.
    Funding the ``wait4`` route from this set is what keeps it from attaching a
    reader to a stream cuprum does not own. The default covers every stream,
    which is what a caller who omits the field and passes real ``PIPE``
    sentinels means.

    The fallback backend does not consult *pipes*: ``create_subprocess_exec``
    attaches a reader only to the ``PIPE`` sentinel, and a raw descriptor
    reaches the child with ``Process.stdout`` left ``None``, so the computed
    stdio values already say everything it needs.

    *pass_fds* names descriptors the child must inherit beyond the three
    standard streams. The supervised spawn uses it to hand its supervisor the
    memfd holding the spawn request and the control socket; every other spawn
    leaves it empty. Both spawn routes accept it, and neither inherits it
    accidentally because ``close_fds`` is the default.

    *cleanup_control_fd* is the host's control socket for a supervised spawn.
    An attachment failure after the fork reaches it before settling the child,
    so a supervisor that already created the command can clean the subtree up
    rather than being killed with it. *failure_grace_s* bounds that settlement;
    a direct spawn leaves both at their defaults, preserving the zero-grace
    spawn-failure route.

    *startup_timer* belongs to supervised startup. A pipe attachment failure
    disarms it before settlement so expiry during cleanup cannot replace that
    earlier error; caller cancellation still propagates through the shield.
    *observation* carries the run identity used to publish failed raw-supervisor
    settlement before the attachment error or cancellation reaches the caller.
    """

    argv: tuple[str, ...]
    stdin: int | None
    stdout: int | None
    stderr: int | None
    env: cabc.Mapping[str, str] | None
    cwd: str | None
    start_new_session: bool = False
    pipes: frozenset[PipeStream] = frozenset({
        STDIN_STREAM,
        STDOUT_STREAM,
        STDERR_STREAM,
    })
    pass_fds: tuple[int, ...] = ()
    cleanup_control_fd: int | None = None
    failure_grace_s: float = 0.0
    startup_timer: asyncio.Timeout | None = None
    observation: _StageObservation | None = None


def _spawn_popen(config: DirectProcessConfig) -> subprocess.Popen[bytes]:
    """Spawn the validated command synchronously before connecting its pipes."""
    # ruff: ignore[subprocess-without-shell-equals-true] - argv validated; shell=False.
    return subprocess.Popen(
        config.argv,
        stdin=config.stdin,
        stdout=config.stdout,
        stderr=config.stderr,
        env=config.env,
        cwd=config.cwd,
        start_new_session=config.start_new_session,
        pass_fds=config.pass_fds,
        shell=False,
    )


async def spawn_wait4_process(
    config: DirectProcessConfig,
) -> asyncio.subprocess.Process:
    """Spawn a direct POSIX child that owns its ``wait4`` resource usage.

    The child exists before its pipes do, so an attachment failure has to clean
    up whatever was already started. That cleanup goes through the run's shared
    teardown rather than a bare ``kill``, for two reasons the previous direct
    call could not cover: the child may lead a group that already holds
    descendants — a shell that forked before the attachment failed — which a
    signal aimed at the leader alone would leave running, and the escalation
    must survive a cancellation arriving on it, or the child is left
    un-reaped with the resource usage this path exists to measure.

    ``start_new_session`` is not merely a spawn flag here: it is the same
    ownership fact ``ProcessGroupPolicy.OWN_GROUP`` selects, so reading it is
    what keeps the spawn and its cleanup from disagreeing about whose group is
    being torn down.

    Returns
    -------
    asyncio.subprocess.Process
        The spawned child, with its pipes attached.
    """
    loop = asyncio.get_running_loop()
    process = _Wait4Process(_spawn_popen(config), loop, config.pipes)
    try:
        await _attach_pipes(process, config.startup_timer)
    except BaseException:
        if config.cleanup_control_fd is not None:
            _request_cleanup(config.cleanup_control_fd)
            # The supervisor is settled here rather than through the shared
            # teardown: `process` is still the raw wait4 child, so that route
            # finds no `_SupervisedProcess` wrapper and reports a delivered
            # stop without waiting for or escalating anything. Awaiting it
            # directly, then killing it as a last resort, keeps this path's
            # bound even when a supervisor stalls, and never signals a group.
            # The settlement is shielded because a cancellation arriving now
            # must not abandon a stalled supervisor un-killed and unreaped.
            await _shielded_cleanup(
                _settle_raw_supervisor(process, observation=config.observation)
            )
        else:
            await _settle_spawned_child(
                process,
                owns_group=config.start_new_session,
                grace=config.failure_grace_s,
            )
        raise
    return process


async def _attach_pipes(
    process: _Wait4Process,
    startup_timer: asyncio.Timeout | None,
) -> None:
    """Disarm the owned startup deadline when attachment fails before cleanup."""
    try:
        await process.connect_pipes()
    except Exception:
        if startup_timer is not None and not startup_timer.expired():
            startup_timer.reschedule(None)
        raise


# A spawn that never completed has no in-flight work left to finish: the child
# was created milliseconds ago and its streams were never attached. The cleanup
# therefore escalates at once, which is what the pre-ownership ``process.kill``
# did. Only the reach of that signal and its shielding change.
_SPAWN_FAILURE_GRACE_S = 0.0


def _request_cleanup(control_fd: int) -> None:
    """Ask a supervisor to clean up after a failed pipe attachment."""
    frame = encode_terminate(force=True)
    # The supervisor may already have exited; the settle below still owns the
    # direct child.
    with contextlib.suppress(OSError):
        os.write(control_fd, frame)


async def _settle_raw_supervisor(
    process: asyncio.subprocess.Process,
    *,
    observation: _StageObservation | None = None,
) -> None:
    """Reap a raw supervisor that was asked to clean up, escalating if it stalls.

    The supervisor was just told to clean up by ``_request_cleanup``, so the
    wait gives it the ordinary cleanup allowance rather than the spawn-failure
    grace: it has descendants to stop and reap before it can exit. A supervisor
    still running at the allowance is killed and awaited again. Expired waits
    are reported inside the shield, including an unreaped child after the last
    wait, before the original attachment error or cancellation is re-raised.

    Group signalling is deliberately absent. The supervisor shares the caller's
    group, so signalling it as a group would reach the caller and its siblings;
    a signal aimed at the supervisor alone leaves the descendants to the
    cleanup request it was already given.
    """
    try:
        await asyncio.wait_for(process.wait(), _SUPERVISED_CLEANUP_ALLOWANCE_S)
    except TimeoutError:
        pass
    else:
        return
    with contextlib.suppress(OSError):
        process.kill()
    reclaimed = True
    try:
        await asyncio.wait_for(process.wait(), _FORCED_EXIT_WAIT_S)
    except TimeoutError:
        reclaimed = False
    report_supervised_cleanup(
        observation,
        SupervisedCleanupReport.allowance_expired(
            process.pid, allowance_s=_SUPERVISED_CLEANUP_ALLOWANCE_S
        ),
    )
    if not reclaimed:
        report_supervised_cleanup(
            observation, SupervisedCleanupReport.reclaim_failed(process.pid)
        )


async def _settle_spawned_child(
    process: asyncio.subprocess.Process,
    *,
    owns_group: bool,
    grace: float = _SPAWN_FAILURE_GRACE_S,
) -> None:
    """Terminate and reap a child whose pipe attachment failed.

    The shared teardown signals the child's target — the group when this run
    owns one — escalates, and awaits the direct child's exit, so reaping stays
    with this path's single ``wait4`` owner rather than being left to whatever
    collects a zombie later.
    """
    await _terminate_all_shielded(
        (process,),
        _TeardownPolicy(grace, owns_group=owns_group),
    )


async def spawn_direct_process(
    config: DirectProcessConfig,
) -> asyncio.subprocess.Process:
    """Spawn a direct process using ``wait4`` where it can own the reap.

    The three stdio values reach the fallback exactly as the spawn layer
    computed them. They must not be rewritten here: ``DEVNULL`` is what an
    unread pipe target resolves to, and promoting it back to ``PIPE`` — because
    the stream appears in *pipes* — would leave the parent holding a pipe
    nobody reads, so a child writing past the buffer would hang in ``write``
    instead of discarding its output. ``create_subprocess_exec`` attaches a
    reader only to the ``PIPE`` sentinel itself; a raw descriptor passes
    through to the child and leaves ``Process.stdout`` ``None``, exactly as
    ``Popen`` does, so no value here needs translating for either backend.

    Returns
    -------
    asyncio.subprocess.Process
        The spawned child, wrapped by :class:`_Wait4Process` when ``wait4``
        can own its reap and by asyncio's own transport otherwise.
    """
    if wait4_resource_measurement_available():
        return await spawn_wait4_process(config)
    return await asyncio.create_subprocess_exec(
        *config.argv,
        stdin=config.stdin,
        stdout=config.stdout,
        stderr=config.stderr,
        env=config.env,
        cwd=config.cwd,
        start_new_session=config.start_new_session,
        pass_fds=config.pass_fds,
    )


def capture_resource_before_spawn() -> _ChildRusageSnapshot | None:
    """Capture aggregate fallback usage only when ``wait4`` is unavailable."""
    return None if wait4_resource_measurement_available() else capture_child_rusage()


def resource_usage_for(
    process: asyncio.subprocess.Process,
    before: _ChildRusageSnapshot | None,
) -> ChildResourceUsage | None:
    """Return owned ``wait4`` usage or the aggregate CPU-only fallback delta."""
    # The typed owner seam covers exactly the direct ``wait4`` owner and the
    # supervised wrapper, which both attribute usage to the command; asyncio's
    # own transport is outside it and falls back to the aggregate delta.
    owned = process.resource_usage if isinstance(process, _ResourceUsageOwner) else None
    return owned or child_rusage_delta(before, capture_child_rusage())


__all__ = [
    "DirectProcessConfig",
    "capture_resource_before_spawn",
    "resource_usage_for",
    "spawn_direct_process",
]
