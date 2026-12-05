"""Fail-open emission for diagnostics raised beside a primary failure.

A logging handler or filter can raise. Where a diagnostic describes an error
that is already propagating, or accompanies teardown, a logging failure must
not replace that error, change bookkeeping, or abort cleanup. This helper is
the shared boundary for those cases: it emits one record and swallows any
synchronous logging failure, including a handler that raises
``CancelledError``.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import logging


def _emit_record(
    logger: logging.Logger,
    level: int,
    msg: str,
    *args: object,
    extra: dict[str, object],
) -> None:
    """Emit one record without letting a handler change the outcome."""
    with contextlib.suppress(Exception, asyncio.CancelledError):
        logger.log(level, msg, *args, extra=extra)
