"""Read cancellation at single-command and pipeline stream boundaries.

Composition injects this adapter into the hook gate. The gate itself uses only
its supplied query, so tests can select a cancellation state without a loop.
"""

from __future__ import annotations

import asyncio


def _reader_cancelled() -> bool:
    """Report whether the current stream consumer is unwinding cancellation."""
    task = asyncio.current_task()
    return task is not None and bool(task.cancelling())
