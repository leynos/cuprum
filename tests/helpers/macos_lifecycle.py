"""Run the POSIX process-lifecycle subset on the macOS advisory leg.

Linux CI runs every Python test on hosts that have procfs, so the behaviour
that exists only for POSIX hosts *without* procfs is never executed on the
platform it was written for. That gap hid the ``ps`` route of the zombie-aware
exit probe (``tests/helpers/process_exit.py``) from the platform which depends
on it, and it left the session and process-group promises unexecuted on macOS.
The manifest records modules, justified deselections and required cases.

The run is guarded by ``tests.helpers.required_outcomes``, which fails on a
skip, an xfail, an empty selection, or any other outcome that would let the leg
report success without proving the behaviour. Run it on a Mac with::

    uv sync --locked --group dev
    uv run python -m tests.helpers.macos_lifecycle

The leg deliberately does not build the compiled extension. Every module here
exercises the Python backend, so ``CUPRUM_STREAM_BACKEND=python`` is fixed
before pytest imports the repository's conftest, and any ambient
``CUPRUM_REQUIRE_RUST_EXTENSION`` is removed rather than allowed to turn a
deliberate Python-only run into a usage error.
"""

from __future__ import annotations

import dataclasses as dc
import os
import platform
import shutil
import sys
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = (
    "DESELECTED",
    "REQUIRED_PASSING",
    "TARGETS",
    "Deselection",
    "main",
)


@dc.dataclass(frozen=True, slots=True)
class Deselection:
    """One case the leg deliberately does not run, and the reason it does not."""

    node_id: str
    reason: str


#: The modules the advisory leg runs. The first two carry the acceptance
#: criteria: the probe's ``ps`` route and the issue #720 descendant regression.
#: The rest pin the POSIX promises around them — process-group ownership,
#: cancellation, deadline teardown, detached launch, and the supervised-
#: descendant contracts.
TARGETS: typ.Final[tuple[str, ...]] = (
    "cuprum/unittests/test_process_exit_probe.py",
    "cuprum/unittests/test_cancelled_run_descendant_tree.py",
    "cuprum/unittests/test_process_group_policy.py",
    "cuprum/unittests/test_process_group_ownership.py",
    "cuprum/unittests/test_process_group_liveness.py",
    "cuprum/unittests/test_direct_start_ownership.py",
    "cuprum/unittests/test_owned_group_start_failure.py",
    "cuprum/unittests/test_group_settlement_duration.py",
    "cuprum/unittests/test_pipeline_process_group_ownership.py",
    "cuprum/unittests/test_pipeline_process_group_run.py",
    "cuprum/unittests/test_process_signal_identity.py",
    "cuprum/unittests/test_process_signal_failure_reporting.py",
    "cuprum/unittests/test_stream_run_owned_group_cancellation.py",
    "cuprum/unittests/test_stream_run_owned_group_deadline.py",
    "cuprum/unittests/test_detached_launch.py",
    "cuprum/unittests/test_detached_launch_lifecycle.py",
    "cuprum/unittests/test_pipeline_post_exit_deadline.py",
    "cuprum/unittests/test_run_no_stream_post_exit_deadline.py",
    "cuprum/unittests/test_safe_cmd_lines_post_exit_deadline.py",
    "cuprum/unittests/test_safe_cmd_lines_paused_timeout.py",
    "cuprum/unittests/test_supervisor_cleanup_contracts.py",
    "cuprum/unittests/test_supervisor_cleanup_rounds.py",
    "cuprum/unittests/test_supervisor_cleanup_scan.py",
    "cuprum/unittests/test_supervisor_cleanup_results.py",
    "cuprum/unittests/test_supervisor_spawn_contracts.py",
    "cuprum/unittests/test_supervisor_descriptor_contracts.py",
    "cuprum/unittests/test_supervisor_process_contracts.py",
    "cuprum/unittests/test_supervisor_reporting_delivery.py",
    "cuprum/unittests/test_supervisor_pipe_settlement.py",
    "cuprum/unittests/test_supervisor_spawn_semantics.py",
    "cuprum/unittests/test_supervised_tree_capability.py",
    "cuprum/unittests/test_supervisor_raw_cleanup_contracts.py",
    "cuprum/unittests/test_wait4_supervisor_settlement.py",
    "cuprum/unittests/test_wait4_process_pipe_release.py",
    "cuprum/unittests/test_supervisor_reclaim_report_contracts.py",
    "cuprum/unittests/test_supervisor_protocol_frames.py",
    "cuprum/unittests/test_supervisor_protocol_frames_properties.py",
    "cuprum/unittests/test_supervisor_protocol_records.py",
    "cuprum/unittests/test_stream_settlement_contracts.py",
    "cuprum/unittests/test_stream_cleanup_contracts.py",
    "cuprum/unittests/test_stream_cancellation_contracts.py",
    "cuprum/unittests/test_stream_reconciliation_contracts.py",
    "cuprum/unittests/test_stream_pipe_window_contracts.py",
    "cuprum/unittests/test_stream_notification_expiry.py",
    "cuprum/unittests/test_line_deferred_activity.py",
    "cuprum/unittests/test_line_deferred_cancellation_identity.py",
    "cuprum/unittests/test_stream_collection_steps.py",
    "cuprum/unittests/test_stream_work_window_contracts.py",
    "cuprum/unittests/test_stream_late_eof_contracts.py",
    "cuprum/unittests/test_stream_abandonment_contracts.py",
    "cuprum/unittests/test_stream_allowance_contracts.py",
    "cuprum/unittests/test_stream_allowance_expiry_contracts.py",
    "cuprum/unittests/test_stream_allowance_abandonment_contracts.py",
    "cuprum/unittests/test_stream_allowance_capture_contracts.py",
    "cuprum/unittests/test_stream_capture_abandonment_contracts.py",
    "cuprum/unittests/test_stream_reconciliation_capture_contracts.py",
    "cuprum/unittests/test_stream_preserving_expiry_failure.py",
    "cuprum/unittests/test_stream_stdin_reclaim_contracts.py",
    "cuprum/unittests/test_supervisor_communicate_shim_contracts.py",
    "cuprum/unittests/test_supervisor_reclaim_channel_deadlines.py",
    "cuprum/unittests/test_supervisor_explicit_clock_contracts.py",
    "cuprum/unittests/test_supervisor_startup_reclaim_contracts.py",
    "cuprum/unittests/test_supervisor_startup_timeout_identity.py",
    "cuprum/unittests/test_supervisor_teardown_deadline_contracts.py",
    "cuprum/unittests/test_supervisor_teardown_remaining_allowance_contracts.py",
)

_PROBE_MODULE = "cuprum/unittests/test_process_exit_probe.py"
_CANCELLED_MODULE = "cuprum/unittests/test_cancelled_run_descendant_tree.py"
_DIRECT_START_MODULE = "cuprum/unittests/test_direct_start_ownership.py"
_PIPELINE_DEADLINE_MODULE = "cuprum/unittests/test_pipeline_post_exit_deadline.py"
_DETACHED_LIFECYCLE_MODULE = "cuprum/unittests/test_detached_launch_lifecycle.py"
_POLICY_MODULE = "cuprum/unittests/test_process_group_policy.py"
_DESCRIPTOR_MODULE = "cuprum/unittests/test_supervisor_descriptor_contracts.py"
_RAW_CLEANUP_MODULE = "cuprum/unittests/test_supervisor_raw_cleanup_contracts.py"
_SPAWN_MODULE = "cuprum/unittests/test_supervisor_startup_reclaim_contracts.py"

_NO_PROCFS = (
    "Darwin has no Linux procfs, so this route parameter skips by "
    "construction. The ps parameter of the same case runs, is required to "
    "pass, and is the route that exists on macOS; portable process-readiness "
    "helpers are tracked in issue #738."
)
_EXTENSION_ABSENT = (
    "the Rust-backend arm needs the compiled extension, which this leg "
    "deliberately does not build: it exercises the Python backend on macOS. "
    "The Python-backend arm of the same case runs and is guarded."
)
_DESCRIPTOR_COUNT = (
    "counts /proc/self/fd, which Darwin does not provide; the portable "
    "readiness helper that would replace it is tracked in issue #738."
)
_LINUX_SUPERVISION = (
    "the supervised-descendant policy exists only on Linux, so this case "
    "skips by construction on Darwin. The policy's refusal before spawn on "
    "every other platform is asserted by the Linux-only policy suite."
)

#: ``(module, case)`` pairs whose supervised-descendant route is Linux-only.
_SUPERVISION_CASES: typ.Final[tuple[tuple[str, str], ...]] = (
    (_POLICY_MODULE, "test_a_host_setup_failure_prevents_the_command"),
    (_POLICY_MODULE, "test_the_supervised_policy_spawns_no_new_session"),
    (_RAW_CLEANUP_MODULE, "test_attachment_failure_sends_a_forced_terminate"),
    (_DESCRIPTOR_MODULE, "test_relocation_failure_releases_acquired_descriptors"),
    (_DESCRIPTOR_MODULE, "test_relocation_failure_closes_the_descriptor"),
    (_SPAWN_MODULE, "test_a_post_start_failure_reclaims_the_running_command"),
)

#: ``(module, case, parameter)`` for every Rust-backend arm the leg removes.
#: The extension is absent by design, so each of these would skip.
_EXTENSION_CASES: typ.Final[tuple[tuple[str, str, str], ...]] = (
    (
        _DIRECT_START_MODULE,
        "test_start_hook_failure_reaps_the_child_before_it_propagates",
        "rust-backend-stdin-direct",
    ),
    (
        _DIRECT_START_MODULE,
        "test_start_hook_failure_reaps_the_child_before_it_propagates",
        "rust-backend-stdin-streamed",
    ),
    (
        _DIRECT_START_MODULE,
        "test_start_hook_failure_reaps_the_child_before_it_propagates",
        "rust-backend-no-stdin-direct",
    ),
    (
        _DIRECT_START_MODULE,
        "test_start_hook_failure_reaps_the_child_before_it_propagates",
        "rust-backend-no-stdin-streamed",
    ),
    (
        _DIRECT_START_MODULE,
        "test_streamed_setup_failure_reclaims_the_started_consumer",
        "rust-backend",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_success_route_drain_is_bounded_by_the_configured_deadline",
        "run-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_success_route_drain_is_bounded_by_the_configured_deadline",
        "run_sync-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_success_route_drain_is_bounded_by_the_configured_deadline",
        "run_bytes-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_success_route_drain_is_bounded_by_the_configured_deadline",
        "run_bytes_sync-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_and_reclaims_an_owned_group",
        "run-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_and_reclaims_an_owned_group",
        "run_sync-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_and_reclaims_an_owned_group",
        "run_bytes-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_and_reclaims_an_owned_group",
        "run_bytes_sync-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_under_an_inherited_group",
        "run-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_under_an_inherited_group",
        "run_sync-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_under_an_inherited_group",
        "run_bytes-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_wait_timeout_drain_is_bounded_under_an_inherited_group",
        "run_bytes_sync-rust",
    ),
    (
        _PIPELINE_DEADLINE_MODULE,
        "test_uncaptured_success_route_does_not_wait_on_the_descendant",
        "rust",
    ),
)


def _node(module: str, case: str) -> str:
    """Return the node ID pytest gives *case* in *module*."""
    return f"{module}::{case}"


def _extension_deselections() -> tuple[Deselection, ...]:
    """Return one reasoned removal for every Rust-backend arm."""
    return tuple(
        Deselection(_node(module, f"{case}[{parameter}]"), _EXTENSION_ABSENT)
        for module, case, parameter in _EXTENSION_CASES
    )


def _supervision_deselections() -> tuple[Deselection, ...]:
    """Return one reasoned removal for every Linux-only supervision case."""
    return tuple(
        Deselection(_node(module, case), _LINUX_SUPERVISION)
        for module, case in _SUPERVISION_CASES
    )


#: Cases removed before pytest starts. Every entry is passed to pytest twice:
#: once as ``--deselect`` and once as ``--expected-deselect``, so the guard
#: rejects both stale predictions and unexpected removals.
DESELECTED: typ.Final[tuple[Deselection, ...]] = (
    Deselection(
        _node(_PROBE_MODULE, "test_a_live_process_is_reported_running[procfs]"),
        _NO_PROCFS,
    ),
    Deselection(
        _node(
            _PROBE_MODULE,
            "test_an_unreaped_zombie_is_reported_exited[procfs]",
        ),
        _NO_PROCFS,
    ),
    Deselection(
        _node(_PROBE_MODULE, "test_a_reaped_process_is_reported_exited[procfs]"),
        _NO_PROCFS,
    ),
    Deselection(
        _node(
            _DETACHED_LIFECYCLE_MODULE,
            "test_the_launch_leaves_no_descriptor_behind",
        ),
        _DESCRIPTOR_COUNT,
    ),
    *_supervision_deselections(),
    *_extension_deselections(),
)

#: These macOS signal, reaping and pipe cases must run and pass.
REQUIRED_PASSING: typ.Final[tuple[str, ...]] = (
    _node(_PROBE_MODULE, "test_a_live_process_is_reported_running[ps]"),
    _node(_PROBE_MODULE, "test_an_unreaped_zombie_is_reported_exited[ps]"),
    _node(_PROBE_MODULE, "test_a_reaped_process_is_reported_exited[ps]"),
    _node(
        _CANCELLED_MODULE,
        "test_cancelled_run_returns_while_a_descendant_holds_its_pipes[inherit]",
    ),
    _node(
        _CANCELLED_MODULE,
        "test_cancelled_run_returns_while_a_descendant_holds_its_pipes[own-group]",
    ),
    _node(
        _CANCELLED_MODULE,
        "test_an_unobservable_descendant_is_skipped_not_passed[inherit]",
    ),
    _node(
        _CANCELLED_MODULE,
        "test_an_unobservable_descendant_is_skipped_not_passed[own-group]",
    ),
)


def _host_report() -> tuple[str, ...]:
    """Return the host facts a triage needs, one line per fact."""
    ps_path = shutil.which("ps") or "<absent>"
    waitid = "available" if hasattr(os, "waitid") else "absent"
    return (
        f"python: {sys.version.split()[0]} ({sys.executable})",
        f"platform: {sys.platform} ({platform.platform()})",
        f"waitid: {waitid}",
        f"ps: {ps_path}",
        "stream backend: python (compiled extension absent by design)",
    )


def _pytest_arguments(extra: cabc.Sequence[str]) -> list[str]:
    """Return the guarded pytest argv for this manifest."""
    arguments = [
        "-v",
        "-rA",
        # Run serially so the guard sees every case sharing the process table.
        "-p",
        "no:xdist",
        "-p",
        "tests.helpers.required_outcomes",
    ]
    for node_id in REQUIRED_PASSING:
        arguments.extend(("--required-outcome", node_id))
    for entry in DESELECTED:
        arguments.extend(("--deselect", entry.node_id))
        arguments.extend(("--expected-deselect", entry.node_id))
    arguments.extend(TARGETS)
    arguments.extend(extra)
    return arguments


def main(extra: cabc.Sequence[str] = ()) -> int:
    """Run the guarded selection and return pytest's exit status.

    Parameters
    ----------
    extra:
        Additional pytest arguments, for a developer's local triage. They are
        appended after the manifest's own arguments so they cannot displace
        the selection or the guard.

    Returns
    -------
    int
        Pytest's exit status: zero only when every selected case passed and
        every required outcome was observed.
    """
    # Select the backend before conftest imports cuprum.
    os.environ["CUPRUM_STREAM_BACKEND"] = "python"
    os.environ.pop("CUPRUM_REQUIRE_RUST_EXTENSION", None)

    import pytest

    for line in _host_report():
        print(f"[macos-lifecycle] {line}")
    return int(pytest.main(_pytest_arguments(tuple(extra))))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
