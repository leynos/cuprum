"""Share text execution between async entry and explicitly scoped sync calls.

Only synchronous calls with line hooks use the internal scoped route. Plain
synchronous calls still dispatch through their public asynchronous method.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._bytes_run import _require_command_result, _require_pipeline_result
from cuprum._command_internals import _ExecutionState, _run_prepared_command
from cuprum._pipeline_config import _PipelineMode, _prepare_pipeline_config_with_scope
from cuprum._pipeline_internals import _enforce_allowlist, _run_pipeline
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._sink_lifecycle import _outcome_for_error
from cuprum._subprocess_context import _resolve_timeout
from cuprum.sh.execution import ExecutionContext, _resolve_stdin_source
from cuprum.sh.output import RunOutputOptions
from cuprum.sh.pipeline_output import _reject_stdio_targets

if typ.TYPE_CHECKING:
    from cuprum._sync_callbacks import _CallbackScope
    from cuprum.sh import CommandResult, PipelineResult, SafeCmd, StdinSource


@dc.dataclass(frozen=True, slots=True)
class _TextRunRequest:
    """Public text arguments carried unchanged into shared execution."""

    output: RunOutputOptions | None
    timeout: float | None
    context: ExecutionContext | None
    stdin: StdinSource | None = None


async def _run_text_command(
    command: SafeCmd,
    request: _TextRunRequest,
    *,
    callback_scope: _CallbackScope | None = None,
) -> CommandResult:
    """Resolve public command arguments and carry explicit callback ownership."""
    out = request.output or RunOutputOptions()
    ctx = request.context or ExecutionContext()
    _enforce_allowlist(command)
    stdin_source = _resolve_stdin_source(request.stdin, ctx)
    effective_timeout = _resolve_timeout(
        timeout=request.timeout, context=request.context
    )
    return _require_command_result(
        await _run_prepared_command(
            command,
            _ExecutionState(
                context=ctx,
                output=out,
                stdin_data=stdin_source,
                timeout=effective_timeout,
                callback_scope=callback_scope,
            ),
        )
    )


async def _run_text_pipeline(
    parts: tuple[SafeCmd, ...],
    request: _TextRunRequest,
    *,
    callback_scope: _CallbackScope | None = None,
) -> PipelineResult:
    """Resolve pipeline text options and scope its internal stream configuration."""
    out = request.output or RunOutputOptions()
    _reject_stdio_targets(out)
    effective_timeout = _resolve_timeout(
        timeout=request.timeout, context=request.context
    )
    config = _prepare_pipeline_config_with_scope(
        out,
        effective_timeout,
        request.context,
        _PipelineMode(callback_scope=callback_scope),
    )
    try:
        return _require_pipeline_result(await _run_pipeline(parts, config))
    except BaseException as run_error:
        await _shielded_cleanup(
            config.sink_bracket.aclose(outcome=_outcome_for_error(run_error))
        )
        raise
