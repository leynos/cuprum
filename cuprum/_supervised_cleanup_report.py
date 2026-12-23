"""Report a supervised run's cleanup outcomes as logs and events.

A supervised cleanup that left descendants, lost its final record, outlived its
allowance, or could not be reclaimed is a reliability outcome an operator must
be able to count. Each outcome is logged for the developer reading one run and
published through the ``group_teardown`` execution event with a closed outcome
value, so the metrics adapter counts it without a pid or survivor list reaching
a label. The report lives here rather than in ``_group_teardown`` so the group
teardown module stays inside the source ceiling; the event publication itself
stays there and is shared.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import types
import typing as typ

from cuprum._fail_open_logging import _emit_record
from cuprum._group_teardown import GroupOutcomeEvent, publish_group_outcome
from cuprum._supervisor_diagnostics import _has_cleanup_diagnostics
from cuprum.events import GroupTeardownOutcome

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum._supervisor_records import _Final

# The supervised cleanup records share the group teardown channel: the
# users' guide names one logger for every teardown diagnostic, and an
# application that attaches a handler there must see these records too.
_LOGGER = logging.getLogger("cuprum._group_teardown")

_MESSAGES: cabc.Mapping[GroupTeardownOutcome, str] = types.MappingProxyType({
    GroupTeardownOutcome.SUPERVISED_CLEANUP_INCOMPLETE: (
        "cuprum.supervised_cleanup_incomplete pid=%s survivors=%s "
        "signals_failed=%s reap_failures=%s budget_expired=%s elapsed_s=%.3f; "
        "descendants of the supervised command outlived its cleanup"
    ),
    GroupTeardownOutcome.SUPERVISED_RECORD_MISSING: (
        "cuprum.supervised_record_missing pid=%s supervisor_status=%r; the "
        "supervisor ended without a final record, so descendant cleanup and "
        "the command's reported usage are unproven"
    ),
    GroupTeardownOutcome.SUPERVISED_ALLOWANCE_EXPIRED: (
        "cuprum.supervised_cleanup_allowance_expired pid=%s allowance_s=%.3f; "
        "the supervisor did not settle within its allowance"
    ),
    GroupTeardownOutcome.SUPERVISED_RECLAIM_FAILED: (
        "cuprum.supervised_reclaim_failed pid=%s; the supervisor did not exit "
        "after SIGKILL, so a command it created may still be running"
    ),
})


@dc.dataclass(frozen=True, slots=True)
class SupervisedCleanupReport:
    """One supervised cleanup outcome, with the facts its record carries."""

    outcome: GroupTeardownOutcome
    operation: str
    pid: int | None
    settle_s: float | None = None
    survivors: tuple[int, ...] | None = None
    signals_failed: tuple[int, ...] | None = None
    reap_failures: tuple[int, ...] | None = None
    budget_expired: bool | None = None
    supervisor_status: int | None = None
    allowance_s: float | None = None

    @classmethod
    def cleanup_incomplete(
        cls,
        pid: int | None,
        final: _Final,
    ) -> SupervisedCleanupReport:
        """Describe a supervised cleanup that left descendants behind."""
        return cls(
            outcome=GroupTeardownOutcome.SUPERVISED_CLEANUP_INCOMPLETE,
            operation="supervised_cleanup",
            pid=pid,
            settle_s=final.elapsed_s,
            survivors=final.survivors,
            signals_failed=final.signals_failed,
            reap_failures=final.reap_failures,
            budget_expired=final.budget_expired,
        )

    @classmethod
    def record_missing(
        cls,
        pid: int | None,
        *,
        supervisor_status: int | None,
    ) -> SupervisedCleanupReport:
        """Describe a supervisor that ended without its final record."""
        return cls(
            outcome=GroupTeardownOutcome.SUPERVISED_RECORD_MISSING,
            operation="supervised_record",
            pid=pid,
            supervisor_status=supervisor_status,
        )

    @classmethod
    def allowance_expired(
        cls,
        pid: int | None,
        *,
        allowance_s: float,
    ) -> SupervisedCleanupReport:
        """Describe a supervisor that outlived its cleanup allowance."""
        return cls(
            outcome=GroupTeardownOutcome.SUPERVISED_ALLOWANCE_EXPIRED,
            operation="supervised_settlement",
            pid=pid,
            allowance_s=allowance_s,
        )

    @classmethod
    def reclaim_failed(cls, pid: int | None) -> SupervisedCleanupReport:
        """Describe a supervisor that could not be reclaimed after SIGKILL."""
        return cls(
            outcome=GroupTeardownOutcome.SUPERVISED_RECLAIM_FAILED,
            operation="supervised_reclaim",
            pid=pid,
        )


def _log_args(report: SupervisedCleanupReport) -> tuple[object, ...]:
    """Return the positional arguments *report*'s template consumes."""
    match report.outcome:
        case GroupTeardownOutcome.SUPERVISED_CLEANUP_INCOMPLETE:
            return (
                report.pid,
                report.survivors,
                report.signals_failed,
                report.reap_failures,
                report.budget_expired,
                report.settle_s,
            )
        case GroupTeardownOutcome.SUPERVISED_RECORD_MISSING:
            return (report.pid, report.supervisor_status)
        case GroupTeardownOutcome.SUPERVISED_ALLOWANCE_EXPIRED:
            return (report.pid, report.allowance_s)
        case _:
            # SUPERVISED_RECLAIM_FAILED carries only the pid.
            return (report.pid,)


def report_supervised_cleanup(
    observation: _StageObservation | None,
    report: SupervisedCleanupReport,
) -> None:
    """Publish the cleanup outcome before a warning handler can interrupt it."""
    publish_group_outcome(
        observation,
        GroupOutcomeEvent(
            pid=report.pid,
            owns_group=False,
            operation=report.operation,
            outcome=report.outcome,
            settle_s=report.settle_s,
        ),
    )
    _LOGGER.warning(_MESSAGES[report.outcome], *_log_args(report))


def report_supervised_final(
    observation: _StageObservation | None,
    command_pid: int | None,
    final: _Final | None,
    supervisor_status: int | None,
) -> None:
    """Report a supervised run's final cleanup outcome, if it has one.

    *command_pid* is the command's own identifier, or ``None`` when the
    supervisor never reported a started command. A missing final record is
    reported either way, because an absent record leaves cleanup unproven
    whether or not the command was ever named.
    """
    if final is None:
        report_supervised_cleanup(
            observation,
            SupervisedCleanupReport.record_missing(
                command_pid,
                supervisor_status=supervisor_status,
            ),
        )
        return
    if final.close_errnos:
        _emit_record(
            _LOGGER,
            logging.WARNING,
            (
                "cuprum.supervised_descriptor_close_failed pid=%s close_errnos=%s",
                (command_pid, final.close_errnos),
            ),
            extra={},
        )
    if not _has_cleanup_diagnostics(final):
        return
    report_supervised_cleanup(
        observation,
        SupervisedCleanupReport.cleanup_incomplete(command_pid, final),
    )


__all__ = [
    "SupervisedCleanupReport",
    "report_supervised_cleanup",
    "report_supervised_final",
]
