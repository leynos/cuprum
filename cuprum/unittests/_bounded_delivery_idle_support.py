"""Shared public-run helpers for bounded idle-delivery tests.

Build commands and pipelines for idle-output tests and inject a recording
queue at the delivery factory. The recorder observes accepted payloads so
tests can compare sink output with admission order across both streams.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum import _delivery_factory
from cuprum._delivery_payload import _DeliveryQueue

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

    from cuprum._delivery_payload import _DeliveryItem
    from cuprum.sh import (
        CommandResult,
        ExecutionContext,
        Pipeline,
        PipelineResult,
        RunOutputOptions,
        SafeCmd,
    )


def _pipeline(
    python: cabc.Callable[..., SafeCmd],
    script: str,
) -> Pipeline:
    """Build a pipeline whose final stage forwards producer output."""
    return python("-c", script) | python(
        "-c",
        "import sys; sys.stdout.write(sys.stdin.read())",
    )


def _target_call(
    target: SafeCmd | Pipeline,
    output: RunOutputOptions,
    context: ExecutionContext,
    *,
    timeout: float | None = None,
) -> cabc.Awaitable[CommandResult | PipelineResult]:
    """Call the selected public command or pipeline route."""
    return target.run(output=output, context=context, timeout=timeout)


async def _run_target(
    target: SafeCmd | Pipeline,
    output: RunOutputOptions,
    context: ExecutionContext,
) -> CommandResult | PipelineResult:
    """Await either selected route from an ``asyncio.run`` coroutine."""
    return await _target_call(target, output, context)


def _record_accepted_idle_bytes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Observe accepted idle payload sizes without changing worker results."""
    accepted_bytes: list[int] = []
    _observe_queue(
        monkeypatch,
        lambda item: (
            accepted_bytes.append(item.payload.source_bytes)
            if item.diagnostics is not None
            else None
        ),
    )
    return accepted_bytes


def _observe_queue(
    monkeypatch: pytest.MonkeyPatch, observe: cabc.Callable[[_DeliveryItem], None]
) -> None:
    """Inject a recording FIFO at the shared run composition boundary."""

    class RecordingQueue(_DeliveryQueue):
        """Observe only successful admissions under the production condition."""

        def enqueue(self, item: _DeliveryItem) -> int | None:
            """Preserve the exact admission decision and order."""
            refused = super().enqueue(item)
            if refused is None:
                observe(item)
            return refused

    resources = dc.replace(_delivery_factory._DEFAULT_RESOURCES, queue=RecordingQueue)
    monkeypatch.setattr(_delivery_factory, "_DEFAULT_RESOURCES", resources)
