"""Diagnostics for a supervised run's final cleanup record.

The wrapper logs the final record's outcome; this module owns the diagnostic
fields and messages so the wrapper stays inside the module-size ceiling. The
logger name is the wrapper's public diagnostic channel, not this module's
``__name__``.

Only the standard library is used.
"""

from __future__ import annotations

import logging
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._supervisor_records import _Final

_LOGGER = logging.getLogger("cuprum._supervisor_process")


_DIAGNOSTIC_FIELDS = (
    "survivors",
    "signals_failed",
    "reap_failures",
    "budget_expired",
)


def _has_cleanup_diagnostics(final: _Final) -> bool:
    """Report whether a final record carries an incomplete-cleanup fact."""
    return any(getattr(final, field) for field in _DIAGNOSTIC_FIELDS)


def _log_final(
    command_pid: int,
    final: _Final | None,
    supervisor_status: int | None,
) -> None:
    """Report a cleanup that left descendants or lost its record."""
    if final is None:
        _LOGGER.warning(
            "cuprum.supervised_record_missing pid=%s supervisor_status=%r; the "
            "supervisor ended without a final record, so descendant cleanup "
            "and the command's reported usage are unproven",
            command_pid,
            supervisor_status,
        )
        return
    if not _has_cleanup_diagnostics(final):
        return
    _LOGGER.warning(
        "cuprum.supervised_cleanup_incomplete pid=%s survivors=%s "
        "signals_failed=%s reap_failures=%s budget_expired=%s elapsed_s=%.3f; "
        "descendants of the supervised command outlived its cleanup",
        command_pid,
        final.survivors,
        final.signals_failed,
        final.reap_failures,
        final.budget_expired,
        final.elapsed_s,
    )


__all__ = ["_has_cleanup_diagnostics", "_log_final"]
