"""Wire messages the supervisor sends to its host.

The exit and final records share a rendering shape; keeping them together in
one small module leaves the runtime focused on process supervision and gives
both messages one definition of their JSON fields.

Only the standard library is used.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._supervisor_cleanup import _Ledger
    from cuprum._supervisor_records import _Final


def _exited_message(ledger: _Ledger) -> dict[str, object]:
    """Render the command's exit record as its wire message.

    Returns
    -------
    dict[str, object]
        The wire message the host decodes before cleanup settles.
    """
    status = ledger.status
    usage = ledger.usage
    return {
        "type": "exited",
        "status": status,
        "exit_code": (None if status is None else os.waitstatus_to_exitcode(status)),
        "usage": None if usage is None else dc.asdict(usage),
    }


def final_message(record: _Final) -> dict[str, object]:
    """Render a final record as its wire message.

    Parameters
    ----------
    record : _Final
        The supervisor's final cleanup record.

    Returns
    -------
    dict[str, object]
        The wire message the host decodes.
    """
    usage = record.usage
    return {
        "type": "final",
        **({"close_errnos": list(record.close_errnos)} if record.close_errnos else {}),
        "status": record.status,
        "exit_code": record.exit_code,
        "usage": None if usage is None else dc.asdict(usage),
        "survivors": list(record.survivors),
        "signals_failed": list(record.signals_failed),
        "reap_failures": list(record.reap_failures),
        "budget_expired": record.budget_expired,
        "escalated": record.escalated,
        "elapsed_s": record.elapsed_s,
    }


__all__ = ["_exited_message", "final_message"]
