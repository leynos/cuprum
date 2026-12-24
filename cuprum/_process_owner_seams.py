"""Typed seams for processes that publish owners' own readings and actions.

The library starts several process shapes: asyncio's own transports, the
``wait4`` owner that measures resource usage, and the supervised wrapper whose
status comes from its supervisor. A few routes accept any of them and need one
optional capability — waiting for an exit report, reading owned usage, or
releasing the parent-side output transports.

Probing for those capabilities with ``getattr`` leaves the dependency implicit
and hides it from type checking. The runtime-checkable protocols here name each
capability once, so a route narrows a general process with an explicit
``isinstance`` test and a non-capable process falls back to its own route.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._rusage import ChildResourceUsage


@typ.runtime_checkable
class _ExitWaiter(typ.Protocol):
    """A process that publishes its exit through the handle's own waiter."""

    async def wait_for_exit(self) -> int:
        """Await exit and publish the status on the handle before returning it.

        A supervised handle also publishes the command's resource usage.
        The caller requests supervisor cleanup separately.
        """


@typ.runtime_checkable
class _ResourceUsageOwner(typ.Protocol):
    """A process that attributes the owner's measured resource usage."""

    @property
    def resource_usage(self) -> ChildResourceUsage | None:
        """The process's own measured usage, or ``None`` until reported."""


@typ.runtime_checkable
class _OutputTransportOwner(typ.Protocol):
    """A process that can release the parent-side output descriptors it owns."""

    def close_output_transports(self) -> None:
        """Close the output descriptors this process's owner keeps open."""


__all__ = [
    "_ExitWaiter",
    "_OutputTransportOwner",
    "_ResourceUsageOwner",
]
