"""Diagnostics for a supervised run's final cleanup record.

The module owns the predicate that decides whether a final record carries an
incomplete-cleanup fact. The report and its log/event channels live in
``cuprum._group_teardown``; this predicate stays stdlib-only so it can be read
beside the record it classifies.

The host emits failure records through the shared fail-open logging adapter.
"""

from __future__ import annotations

import logging
import typing as typ

from cuprum._fail_open_logging import _emit_record

_LOGGER = logging.getLogger("cuprum._supervisor_process")

if typ.TYPE_CHECKING:
    from cuprum._supervisor_records import _Final

_DIAGNOSTIC_FIELDS = (
    "survivors",
    "signals_failed",
    "reap_failures",
    "budget_expired",
)


def _has_cleanup_diagnostics(final: _Final) -> bool:
    """Report whether a final record carries an incomplete-cleanup fact."""
    return any(getattr(final, field) for field in _DIAGNOSTIC_FIELDS)


def _log_supervisor_failed(
    pid: int,
    *,
    stage: str,
    errno: int | None,
    message: str,
) -> None:
    """Report a supervisor failure record that ended the command unproven."""
    _emit_record(
        _LOGGER,
        logging.WARNING,
        (
            (
                "cuprum.supervised_supervisor_failed pid=%s stage=%s errno=%r "
                "message=%s; the supervisor ended without a final record"
            ),
            (pid, stage, errno, message),
        ),
        extra={},
    )
