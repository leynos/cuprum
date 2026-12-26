"""Signal delivery for a teardown, and its refusal report.

A teardown's signal has two outcomes worth separating: a target that has
already gone is the benign race a teardown tolerates, while a wider ``OSError``
is a process this run believes is running and could not signal. The helper that
delivers the signal therefore also reports the second outcome, so the syscall's
answer and its interpretation are one decision rather than two that must agree.
"""

from __future__ import annotations

import enum
import os
import signal
import typing as typ

from cuprum._group_teardown import GroupTeardownReport, report_group_teardown

if typ.TYPE_CHECKING:
    import asyncio

    from cuprum._pipeline_types import _StageObservation


class SignalDelivery(enum.Enum):
    """What the teardown signal call returned.

    ``TARGET_GONE`` is the tolerated race where the target vanished before the
    signal; ``REFUSED`` is a wider ``OSError`` the caller must report. Both
    mean no signal arrived, so a caller that only needs to know whether the
    target was signalled checks ``DELIVERED`` rather than truthiness.
    """

    DELIVERED = "delivered"
    TARGET_GONE = "target_gone"
    REFUSED = "refused"


def signal_or_publish_refusal(
    process: asyncio.subprocess.Process,
    *,
    observation: _StageObservation | None,
    owns_group: bool,
    group_signal: int,
) -> SignalDelivery:
    """Signal the teardown target and publish a refusal if the kernel denies it.

    One function rather than a delivery helper plus a wrapper: the syscall's
    answer and its interpretation are one decision, and this is the only place
    the kernel's refusal is observed, so the tolerance and the report share a
    frame rather than needing two that agree on which exception means what.

    *observation* is the execution this signal acts for, and it is a single
    value rather than a sequence because a signal has exactly one target: the
    caller pairs it with the target it is about to signal, so a pipeline
    teardown reaching stage two reports against stage two rather than against
    whichever execution happened to be first. ``None`` is the routes with no
    execution to correlate with, which keep the log record alone.

    *owns_group* is true only for a child spawned with
    ``start_new_session=True``, which makes it the leader of its own session and
    group. The group is therefore named by the child's own process identifier,
    which needs no ``os.getpgid`` lookup and is one this run created. That flag
    is the whole of the route choice, so the direct-child route is derived from
    it here rather than passed alongside it: the two could otherwise contradict
    each other, describing a group signal delivered to a direct child.

    The name identifies a group this run made; it does not guarantee that group
    still exists or still holds the name. The caller reaches this function only
    after the settlement probe declined to veto, and
    :mod:`cuprum._process_group` records the reuse windows that leaves open.

    Signalling the group rather than the direct child is what lets a child's
    descendants reach end-of-file on inherited pipes;
    :class:`~cuprum.sh.ProcessGroupPolicy` documents what stays out of reach.

    The two ways a signal can fail to arrive are not the same. A
    ``ProcessLookupError`` is the race both routes already tolerate — the target
    went before the signal could be delivered — so it is passed over silently. A
    wider ``OSError`` is a target this run believes is there and could not
    signal, and silence there would conflate two outcomes that both reach the
    caller as the same ``False``: a teardown that found nothing to do, and one
    that failed. Only a record distinguishes them. The routes report an absent
    target differently too: ``os.killpg`` raises ``ProcessLookupError`` where
    :meth:`subprocess.Popen.send_signal` suppresses it (bpo-40550).

    A logging handler the application installed can still raise out of the
    ``warning`` call, which is left to propagate: the branch is already abnormal.

    Returns
    -------
    SignalDelivery
        ``DELIVERED`` when the signal call returned without raising,
        ``TARGET_GONE`` for the benign ``ProcessLookupError`` race, or
        ``REFUSED`` when the kernel refused the signal and it was reported.
    """
    try:
        if owns_group and process.pid is not None:
            os.killpg(process.pid, group_signal)
        else:
            # ``terminate`` is SIGTERM and ``kill`` is SIGKILL, and *group_signal*
            # is only ever one of those two, so the direct route follows from the
            # signal rather than needing a caller to name the method as well.
            process.terminate() if group_signal == signal.SIGTERM else process.kill()
    except ProcessLookupError:
        return SignalDelivery.TARGET_GONE
    except OSError as exc:
        report_group_teardown(
            observation,
            GroupTeardownReport.signal_refused(
                pid=process.pid,
                owns_group=owns_group,
                signal_number=group_signal,
            ),
            exc,
        )
        return SignalDelivery.REFUSED
    return SignalDelivery.DELIVERED
