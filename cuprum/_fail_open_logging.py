"""Fail-open emission for diagnostics raised beside a primary failure.

A logging handler or filter can raise. Where a diagnostic describes an error
that is already propagating, or accompanies teardown, a logging failure must
not replace that error, change bookkeeping, or abort cleanup. This helper is
the shared boundary for those cases: it builds and emits one record inside a
guard that suppresses ``Exception`` and ``CancelledError``. Other
``BaseException`` subclasses, including ``SystemExit`` and
``KeyboardInterrupt``, still propagate.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import logging

# A log message and its lazy ``%``-style arguments.
type _Message = tuple[str, tuple[object, ...]]


@dc.dataclass(frozen=True, slots=True)
class _LogOptions:
    """Logging keyword options applied to one fail-open record."""

    extra: dict[str, object]
    exc_info: bool = False


def _log_guarded(
    logger: logging.Logger,
    level: int,
    message: _Message,
    options: _LogOptions,
) -> None:
    """Log one record without letting a handler or format failure escape."""
    text, args = message
    with contextlib.suppress(Exception, asyncio.CancelledError):
        if options.exc_info:
            logger.log(level, text, *args, extra=options.extra, exc_info=True)
        else:
            logger.log(level, text, *args, extra=options.extra)


def _emit_record(
    logger: logging.Logger,
    level: int,
    message: _Message,
    *,
    extra: dict[str, object],
) -> None:
    """Emit one record without letting a handler or format failure escape."""
    _log_guarded(logger, level, message, _LogOptions(extra=extra))
