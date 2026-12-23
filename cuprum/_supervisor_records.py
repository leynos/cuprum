"""Record types shared by the supervisor's host and runtime.

The control protocol has five record shapes: the spawn request the host writes
into a memfd, the started announcement, an error raised before or during
supervision, the final record that resolves the run, and the host's terminate
request. Keeping the record declarations separate from the framing and
validation code gives each module one responsibility and keeps the codec's
mean complexity within the project's CodeScene threshold.

Everything here is standard-library only, because ``cuprum._supervise`` loads
it in a fresh interpreter that has not imported Cuprum.
"""

from __future__ import annotations

import dataclasses as dc

_PROTOCOL_VERSION = 1

# Failure stages the supervisor can report before it creates a command. A
# failure at any other stage leaves open the possibility a command existed.
_PRE_COMMAND_FAILURE_STAGES = frozenset({
    "subreaper",
    "descriptor",
    "proc",
    "signals",
    "spawn_input",
    "spawn",
})


class _ProtocolError(Exception):
    """A control frame is not one of the records this protocol defines."""


@dc.dataclass(frozen=True, slots=True)
class _SpawnRequest:
    """What the host asks the supervisor to start and how to clean up."""

    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...] | None
    cwd: str | None
    grace: float


@dc.dataclass(frozen=True, slots=True)
class _Usage:
    """The command's own ``wait4`` usage, already normalized to bytes."""

    max_rss_bytes: int
    user_cpu_seconds: float
    system_cpu_seconds: float


@dc.dataclass(frozen=True, slots=True)
class _Started:
    """The command has been created; its identifier is the public one."""

    pid: int


@dc.dataclass(frozen=True, slots=True)
class _Failure:
    """The supervisor could not start or supervise the command."""

    stage: str
    errno: int | None
    message: str
    filename: str | None = None
    close_errnos: tuple[int, ...] = ()

    @property
    def diagnostic(self) -> str:
        """Describe the primary error and any subsequent release failures."""
        if self.close_errnos:
            return f"{self.message} (close_errnos={self.close_errnos})"
        return self.message

    @property
    def is_pre_command(self) -> bool:
        """Whether this failure confirms no command was ever created."""
        return self.stage in _PRE_COMMAND_FAILURE_STAGES


@dc.dataclass(frozen=True, slots=True)
class _Exited:
    """The command's exit status and usage, published before cleanup."""

    status: int | None
    exit_code: int | None
    usage: _Usage | None


@dc.dataclass(frozen=True, slots=True)
class _Final:
    """How the command ended and what cleanup left behind."""

    status: int | None
    exit_code: int | None
    usage: _Usage | None
    survivors: tuple[int, ...]
    signals_failed: tuple[int, ...]
    reap_failures: tuple[int, ...]
    budget_expired: bool
    elapsed_s: float
    escalated: bool = False
    close_errnos: tuple[int, ...] = ()


__all__ = [
    "_Exited",
    "_Failure",
    "_Final",
    "_ProtocolError",
    "_SpawnRequest",
    "_Started",
    "_Usage",
]
