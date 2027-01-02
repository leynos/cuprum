"""Build the spawn configuration for one resolved run.

The direct and supervised routes share the same argv and stdio resolution; only
the ownership keyword and the supervisor's grace differ. Keeping both builders
here leaves ``_spawn_subprocess`` a short orchestration frame and gives the
resolution rules one definition. The builders read the resolved execution
bundle rather than picking fields at the call site, so a stream binding or an
owned target cannot be interpreted differently on the two routes.
"""

from __future__ import annotations

import os
import typing as typ

from cuprum._context_policy import _merge_env
from cuprum._stdio_ownership import _output_stdio, _stdin_stdio
from cuprum._subprocess_context import _cwd_arg, _ownership_spawn_kwargs
from cuprum._supervisor_spawn_request import _SupervisedSpawnConfig
from cuprum._wait4_spawn import DirectProcessConfig

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._constants import PipeStream
    from cuprum._subprocess_spawn import _SubprocessExecution


class _SpawnCommonFields(typ.TypedDict):
    """The argv, stdio, pipes, environment, and directory both routes share."""

    argv: tuple[str, ...]
    stdin: int | None
    stdout: int | None
    stderr: int | None
    pipes: frozenset[PipeStream]
    env: cabc.Mapping[str, str] | None
    cwd: str | None


def _common_fields(
    execution: _SubprocessExecution,
    opened: cabc.Mapping[str, int],
) -> _SpawnCommonFields:
    """Resolve the spawn inputs the direct and supervised routes share.

    Returns
    -------
    _SpawnCommonFields
        The argv, stdio, pipes, environment, and directory for the spawn.
    """
    argv = (execution.observation.argv0, *execution.cmd.argv)
    return _SpawnCommonFields(
        argv=argv,
        stdin=_stdin_stdio(execution.stdio.stdin),
        stdout=_output_stdio(
            execution.stdio.stdout,
            opened.get(execution.stdio.stdout.stream),
            consumes=execution.consumes_stdout,
        ),
        stderr=_output_stdio(
            execution.stdio.stderr,
            opened.get(execution.stdio.stderr.stream),
            consumes=execution.consumes_stderr,
        ),
        pipes=execution.pipes,
        env=_merge_env(execution.ctx.env, execution.ctx.env_mode),
        cwd=_cwd_arg(execution.ctx.cwd),
    )


def direct_spawn_config(
    execution: _SubprocessExecution,
    opened: cabc.Mapping[str, int],
) -> DirectProcessConfig:
    """Return the ordinary direct-child spawn configuration.

    Parameters
    ----------
    execution : _SubprocessExecution
        The resolved run inputs, process-group policy, and observation.
    opened : collections.abc.Mapping[str, int]
        Descriptors already opened for file-backed stdio targets. The builder
        borrows them; the caller retains ownership and closes them, as
        ``_spawn_subprocess`` does in a ``finally`` block after the spawn
        attempt.

    Returns
    -------
    DirectProcessConfig
        The config the direct spawn route consumes.
    """
    fields = _common_fields(execution, opened)
    # Raises before spawning when the platform cannot honour the policy, so
    # the failure names the option rather than arriving as a run that quietly
    # contained nothing.
    return DirectProcessConfig(
        **fields,
        **_ownership_spawn_kwargs(execution.process_group),
    )


def _inherited_environment() -> dict[str, str]:
    """Snapshot the host environment at the supervised-spawn edge."""
    return dict(os.environ)


def supervised_spawn_config(
    execution: _SubprocessExecution,
    opened: cabc.Mapping[str, int],
) -> _SupervisedSpawnConfig:
    """Return the supervised-route spawn configuration.

    The supervisor is spawned in the caller's session and needs the command's
    resolved environment, directory, stdio, and grace rather than its own.

    Parameters
    ----------
    execution : _SubprocessExecution
        The resolved run inputs, process-group policy, deadline, and clock.
    opened : collections.abc.Mapping[str, int]
        Descriptors already opened for file-backed stdio targets. The builder
        borrows them; the caller retains ownership and closes them, as
        ``_spawn_subprocess`` does in a ``finally`` block after the spawn
        attempt.

    Returns
    -------
    _SupervisedSpawnConfig
        The config the supervisor spawn consumes.

    Raises
    ------
    ValueError
        If the platform cannot honour the supervised policy.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError propagates from _ownership_spawn_kwargs.
    fields = _common_fields(execution, opened)
    _ownership_spawn_kwargs(execution.process_group)
    deadline = None
    if execution.timeout is not None:
        deadline = execution.started_at + execution.timeout
    return _SupervisedSpawnConfig(
        **fields,
        grace=execution.ctx.cancel_grace,
        inherited_environment=_inherited_environment() if fields["env"] is None else {},
        deadline=deadline,
        clock=execution.observation.monotonic_clock,
        configured_timeout=execution.timeout,
        observation=execution.observation,
    )


__all__ = ["direct_spawn_config", "supervised_spawn_config"]
