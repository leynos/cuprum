"""Cancellation policy for the lifetime-budget race.

The composition cancels the interaction before the ownership context is left
and joins it afterwards. These helpers decide whether a cancellation request
is still needed, never issue a second one while cleanup is unwinding, and
classify an interaction that ended cancelled. The race orchestration that uses
them lives in :mod:`cuprum.unittests._lifetime_budget_race`.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import asyncio


def _cancel_pending(interaction: asyncio.Task[typ.Any] | None) -> None:
    """Cancel *interaction* when it is still pending."""
    if interaction is not None and not interaction.done():
        interaction.cancel()


def _should_cancel(
    interaction: asyncio.Task[typ.Any] | None,
    *,
    keep: bool,
) -> bool:
    """Whether the scope should request cancellation of *interaction*."""
    if keep or interaction is None:
        return False
    if interaction.done():
        return False
    return interaction.cancelling() == 0


def _cancel_unless_already(
    interaction: asyncio.Task[typ.Any] | None,
    *,
    cancelled: bool,
) -> bool:
    """Cancel *interaction* only when it has no cancellation pending.

    An interaction that cancelled itself and is unwinding its ``finally`` is
    still pending, but a second request would interrupt that cleanup or
    discard the error it was about to raise. ``cancelling()`` distinguishes
    the two cases without assuming anything about elapsed time.

    Returns
    -------
    bool
        ``True`` when this call requested the cancellation, not merely when
        the task was pending.
    """
    if cancelled:
        return False
    if interaction is None or interaction.done():
        return False
    if interaction.cancelling() != 0:
        return False
    interaction.cancel()
    return True


def _ended_cancelled(interaction: asyncio.Task[typ.Any] | None) -> bool:
    """Whether *interaction* finished as cancelled.

    Returns
    -------
    bool
        ``True`` when the task exists and reports a cancellation.
    """
    return interaction is not None and interaction.cancelled()
