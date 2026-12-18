"""Plain processes stay on their own routes, outside the owner seams.

The routes that wait for exits, read resource usage, settle supervisors, and
release output transports accept every process shape the library starts. These
cases prove that each route narrows a process through its typed seam, so a
plain process the library did not adopt is never sent through a supervised or
owned-process path.
"""

from __future__ import annotations

import asyncio
import types
import typing as typ

from cuprum import _supervisor_teardown, _wait4_spawn
from cuprum._process_exit import _await_process_exit
from cuprum._process_owner_seams import (
    _ExitWaiter,
    _OutputTransportOwner,
    _ResourceUsageOwner,
)
from cuprum._rusage import ChildResourceUsage
from cuprum._subprocess_execution import _settle_run_watchdogs
from cuprum._subprocess_startup_abandon import _release_output_transports
from cuprum._supervisor_pipes import _release_failed_startup

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._subprocess_execution import _SubprocessExecution


class _PlainProcess:
    """A process double with asyncio's members and no owner capability."""

    pid = 4_242
    returncode: int | None = None

    def __init__(self) -> None:
        """Start running and record whether its own waiter was used."""
        self.waited = False

    async def wait(self) -> int:
        """Publish a status through the plain asyncio-style route."""
        self.waited = True
        await asyncio.sleep(0)
        self.returncode = 5
        return 5


def test_await_process_exit_keeps_a_plain_process_on_its_own_wait() -> None:
    """A process outside the exit-waiter seam is polled as a plain child."""
    process = _PlainProcess()
    assert not isinstance(process, _ExitWaiter), (
        "a plain process must not satisfy the supervised exit-waiter seam"
    )

    async def run_case() -> int:
        """Wait through the plain process's own ``wait`` method."""
        return await _await_process_exit(
            typ.cast("asyncio.subprocess.Process", process)
        )

    assert asyncio.run(run_case()) == 5, "the plain wait must report its status"
    assert process.waited, "the plain process must use its own waiter"


def test_settle_run_watchdogs_does_not_settle_a_plain_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain process is refused by the supervised narrowing before settlement.

    ``_settle_run_watchdogs`` may call ``settle_cleanup`` on every policy's
    exit path, so the case proves the supervised settlement itself is never
    reached for a process without the supervised view.
    """

    async def forbidden(_process: object) -> None:
        """Fail if a plain process is routed into supervised settlement."""
        await asyncio.sleep(0)
        message = "a plain process must not enter supervised settlement"
        raise AssertionError(message)

    monkeypatch.setattr(_supervisor_teardown, "_settle_cleanup", forbidden)
    process = types.SimpleNamespace(pid=4_242, returncode=0)
    execution = typ.cast("_SubprocessExecution", types.SimpleNamespace(idle=None))

    async def run_case() -> None:
        """Run the watchdog settlement against a plain process."""
        await _settle_run_watchdogs(
            typ.cast("asyncio.subprocess.Process", process),
            execution,
        )

    asyncio.run(run_case())
    assert (
        _supervisor_teardown.supervised_view(
            typ.cast("asyncio.subprocess.Process", process)
        )
        is None
    ), "a plain process must not narrow to a supervised view"


def test_resource_usage_for_falls_back_for_a_plain_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process outside the usage seam uses the aggregate waiver delta."""
    fallback = ChildResourceUsage(1024, 0.25, 0.125)
    owner_usage = ChildResourceUsage(4096, 1.5, 0.75)

    def fallback_delta(_before: object, _after: object) -> ChildResourceUsage:
        """Return the aggregate fallback usage."""
        return fallback

    def capture() -> object:
        """Return a placeholder usage snapshot."""
        return object()

    monkeypatch.setattr(_wait4_spawn, "capture_child_rusage", capture)
    monkeypatch.setattr(_wait4_spawn, "child_rusage_delta", fallback_delta)
    plain = types.SimpleNamespace(returncode=0)
    owner = types.SimpleNamespace(resource_usage=owner_usage)

    assert not isinstance(plain, _ResourceUsageOwner), (
        "a plain process must not satisfy the resource-usage seam"
    )
    assert isinstance(owner, _ResourceUsageOwner), (
        "an owner exposing resource_usage must satisfy the resource-usage seam"
    )
    assert (
        _wait4_spawn.resource_usage_for(
            typ.cast("asyncio.subprocess.Process", plain), None
        )
        is fallback
    ), "a plain process must use the aggregate fallback delta"
    assert (
        _wait4_spawn.resource_usage_for(
            typ.cast("asyncio.subprocess.Process", owner), None
        )
        is owner_usage
    ), "an owner must report its own measured usage"


class _ClosingTransport:
    """A transport double recording its close request."""

    def __init__(self, closed: list[bool]) -> None:
        """Record each close into *closed*."""
        self._closed = closed

    def close(self) -> None:
        """Record the close."""
        self._closed.append(True)


class _Stream:
    """A stream double exposing a transport under asyncio's private name."""

    def __init__(self, closed: list[bool]) -> None:
        """Attach a transport that records its close."""
        self._transport = _ClosingTransport(closed)


def test_release_output_transports_keeps_a_plain_process_on_asyncio() -> None:
    """A plain process closes its asyncio stream transports, not an owner hook."""
    closed: list[bool] = []
    process = types.SimpleNamespace(
        pid=4_242,
        stdout=_Stream(closed),
        stderr=_Stream(closed),
    )
    execution = typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(observation=types.SimpleNamespace(exec_id="plain")),
    )

    assert not isinstance(process, _OutputTransportOwner), (
        "a plain process must not satisfy the output-transport owner seam"
    )

    async def run_case() -> None:
        """Release the plain process's parent-side output descriptors."""
        await _release_output_transports(
            typ.cast("asyncio.subprocess.Process", process),
            execution,
        )

    asyncio.run(run_case())
    assert closed == [True, True], (
        f"both asyncio stream transports must close; got {closed!r}"
    )


def test_release_failed_startup_keeps_a_plain_delegate_on_asyncio() -> None:
    """A delegate without the owner hook closes its stream transports."""
    closed: list[bool] = []
    delegate = types.SimpleNamespace(
        stdin=None,
        stdout=_Stream(closed),
        stderr=_Stream(closed),
    )

    assert not isinstance(delegate, _OutputTransportOwner), (
        "a plain delegate must not satisfy the output-transport owner seam"
    )
    _release_failed_startup(typ.cast("asyncio.subprocess.Process", delegate))
    assert closed == [True, True], (
        f"both asyncio stream transports must close; got {closed!r}"
    )
