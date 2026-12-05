"""Structured log records for the GitHub Actions stop-command lease.

One lease is shared by every session writing to the same destination, so a
failure inside it damages sessions that never raised. These records let an
operator correlate a shielded destination with the session that caused it.
They deliberately omit the stop-commands token, the annotation text, and every
frame body: the token is the shield, and annotation titles may carry caller
data. Only the failure category (the exception type) is reported, never the
exception message, which can embed paths or other variable content.

Debug records trace the lease transitions; warnings mark the failure boundaries
where the adapter gives up on a destination. The library only emits records;
the embedding application decides where they are handled.
"""

from __future__ import annotations

import logging
import typing as typ

from cuprum._fail_open_logging import _emit_record

_LOGGER = logging.getLogger("cuprum.sinks.github_actions")


class _LeaseView(typ.Protocol):
    """The lease fields these records report."""

    holders: int
    deferred: list[tuple[str, ...]]
    destination: typ.IO[str]


def transition(operation: str, entry: _LeaseView) -> None:
    """Record one lease state transition at debug level.

    Parameters
    ----------
    operation
        The transition: ``open``, ``join``, ``release``, ``queue``,
        ``defer``, ``abandon``, or ``retire``. ``queue`` records an
        annotation entering the deferred queue; ``defer`` records an
        annotation-only close leaving it there behind a busy destination;
        ``abandon`` records a submitter that found its entry already retired.
    entry
        The lease whose holder count and pending queue describe the state.
    """
    _emit_record(
        _LOGGER,
        logging.DEBUG,
        "github actions lease %s",
        operation,
        extra={
            "event": "cuprum.github_actions_lease_transition",
            "operation": operation,
            "holders": entry.holders,
            "pending_annotations": len(entry.deferred),
            "destination_type": type(entry.destination).__name__,
        },
    )


def failed(
    operation: str,
    error: BaseException,
    entry: _LeaseView,
    *,
    dropped: int,
) -> None:
    """Record a lease failure at a stable operation boundary.

    Parameters
    ----------
    operation
        The failing operation: ``open``, ``release``, ``annotate``, or
        ``acquire_lock``.
    error
        The propagating exception; only its type name is recorded.
    entry
        The lease whose holder count and pending queue describe the damage.
    dropped
        The queued annotations this failure discards. A bounded lock wait
        drops nothing, because the entry remains live for a later close.
    """
    _emit_record(
        _LOGGER,
        logging.WARNING,
        "github actions lease %s failed",
        operation,
        extra={
            "event": "cuprum.github_actions_lease_failed",
            "operation": operation,
            "error_category": type(error).__name__,
            "holders": entry.holders,
            "dropped_annotations": dropped,
            "destination_type": type(entry.destination).__name__,
        },
    )
