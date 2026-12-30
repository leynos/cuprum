"""Contract tests for the mutation-testing caller workflow.

The executable logic lives in the ``leynos/shared-actions`` reusable
workflow, which carries its own unit and integration tests; cuprum's
caller is declarative configuration. These tests parse the caller with
PyYAML and assert the contract it must uphold, so drift (repointing the
pin at a branch, widening permissions, losing the mutmut caller
configuration, or opting out of the environment preflight) fails CI on
the pull request rather than surfacing in a scheduled or manual run.

The caller must reference the correct reusable workflow at a commit
SHA; Dependabot owns the SHA value itself, so these tests match the
pin shape (a 40-character lowercase hex commit SHA) rather than a
specific documented SHA. That keeps routine Dependabot bump PRs from
failing this contract.

Only the Python package is enrolled: the pinned mutation-cargo.yml
reusable workflow always fans a repository-root cargo-mutants target
out for ``workflow_dispatch`` full runs, and cuprum has no
repository-root Cargo.toml, so a Rust job cannot ride the shared
workflow at this pin.

The caller opts into the shared environment preflight. It checks the
``[tool.mutation-preflight]`` declaration pinned by
``cuprum/unittests/test_mutmut_config_contract.py`` before mutmut
enumerates a mutant, and the pinned shared revision uploads both the
preflight report and a failing baseline's bounded capture under
``always()``. That is why the caller declares no diagnostics job of its
own.

The workflow also declares a ``report-failure`` job that reports a failed
scheduled run through the shared ``report-scheduled-failure`` action. These
tests pin that job's exact name set, dependency, schedule-only failure guard,
least-privilege permission, concurrency and shared-action pin. The reporting
job's runner, timeout, action inputs, step-level conditions and live issue
creation are intentionally unasserted, as is the particular commit SHA
(Dependabot owns that value) and any behaviour owned by the shared action.
"""

from __future__ import annotations

import re
import typing as typ
from pathlib import Path

from tests.helpers.ci_expression_arms import normalized
from tests.helpers.ci_shared_actions import SHARED_ACTIONS_PREFIX, uses_shared_action
from tests.helpers.strict_yaml import load

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "mutation-testing.yml"
)

#: Matches the caller pinning the correct reusable workflow path to a
#: full 40-character lowercase hex commit SHA, without asserting which
#: SHA: Dependabot owns that value.
USES_RE = re.compile(
    r"^leynos/shared-actions/\.github/workflows/mutation-mutmut\.yml@[0-9a-f]{40}$"
)

#: The exact caller configuration: flat layout, so change detection
#: watches the cuprum/ package and no src/ prefix is stripped before
#: module-glob translation; mutmut is pinned to 3.8.1 because 3.7.0 and
#: 3.8.0 call ``item._nodeid``, which pytest 9.2.0 removed, aborting the
#: unchanged-source baseline in the stats phase (boxed/mutmut#615), while
#: 3.6.0 lacked the async-generator trampoline cleanup fix; the job installs
#: the Makefile parser it parses and prepares the environment the baseline's
#: nested processes import from; and the shared environment preflight is
#: enabled so a missing sandbox input or command fails as a named finding
#: before enumeration.
EXPECTED_WITH = {
    "paths": "cuprum/",
    "module-prefix-strip": "",
    "mutmut-version": "3.8.1",
    "install-makeutil": True,
    "prepare-environment": True,
    "preflight": True,
}

REPORT_FAILURE_JOB = "report-failure"
REPORT_SCHEDULED_FAILURE = "report-scheduled-failure"
REPORT_SCHEDULED_FAILURE_PATH = f"{SHARED_ACTIONS_PREFIX}{REPORT_SCHEDULED_FAILURE}"

#: Compared as a complete, whitespace-normalized expression: dropping
#: ``always()``, widening the event or failure check, or appending a bypass
#: such as ``|| true`` changes the comparison result.
EXPECTED_REPORT_FAILURE_IF = (
    "always() && github.event_name == 'schedule' && contains(needs.*.result, 'failure')"
)

EXPECTED_REPORT_FAILURE_CONCURRENCY_GROUP = "report-failure-mutation-testing"


def _load() -> dict[typ.Any, typ.Any]:
    """Parse the workflow file."""
    workflow = load(WORKFLOW_PATH.read_text(encoding="utf-8"), WORKFLOW_PATH.name)
    assert isinstance(workflow, dict), "the workflow must parse to a mapping"
    return workflow


def _triggers(workflow: dict[typ.Any, typ.Any]) -> dict[typ.Any, typ.Any]:
    """Return the ``on:`` mapping (PyYAML parses the bare key as True)."""
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict), "the workflow must declare an on: mapping"
    return triggers


def _jobs(workflow: dict[typ.Any, typ.Any]) -> dict[typ.Any, typ.Any]:
    """Return the declared jobs mapping."""
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "the workflow must declare a jobs mapping"
    return jobs


def _mutation_job(workflow: dict[typ.Any, typ.Any]) -> dict[typ.Any, typ.Any]:
    """Return the job calling the shared reusable workflow."""
    return _jobs(workflow)["mutation-python"]


def _report_failure_job(
    workflow: dict[typ.Any, typ.Any],
) -> dict[typ.Any, typ.Any]:
    """Return the job that reports a failed scheduled run."""
    job = _jobs(workflow).get(REPORT_FAILURE_JOB)
    assert isinstance(job, dict), "the workflow must declare a report-failure job"
    return job


def _report_failure_steps(
    workflow: dict[typ.Any, typ.Any],
) -> list[dict[typ.Any, typ.Any]]:
    """Return the steps of the scheduled-failure reporting job."""
    steps = _report_failure_job(workflow).get("steps")
    assert isinstance(steps, list), "jobs.report-failure must declare steps"
    assert all(isinstance(step, dict) for step in steps), (
        "every jobs.report-failure step must be a mapping"
    )
    return steps


def test_uses_reference_is_pinned_to_a_commit_sha() -> None:
    """The job must call mutation-mutmut.yml pinned to a full commit SHA."""
    uses = _mutation_job(_load()).get("uses")
    assert uses is not None, "jobs.mutation-python.uses is missing"
    assert USES_RE.match(uses), (
        f"jobs.mutation-python.uses must reference "
        "leynos/shared-actions/.github/workflows/mutation-mutmut.yml pinned "
        f"to a full 40-character lowercase hex commit SHA (not a branch or "
        f"tag), got {uses!r}"
    )


def test_job_permissions_are_exactly_least_privilege() -> None:
    """The job grants contents: read and id-token: write, nothing broader."""
    permissions = _mutation_job(_load()).get("permissions")
    assert permissions == {"contents": "read", "id-token": "write"}, (
        "jobs.mutation-python.permissions must be exactly "
        f"{{'contents': 'read', 'id-token': 'write'}}, got {permissions!r}"
    )


def test_workflow_default_permissions_are_empty() -> None:
    """The workflow-level default token scope is empty."""
    workflow = _load()
    assert workflow.get("permissions") == {}, (
        f"top-level permissions must be an empty mapping, got "
        f"{workflow.get('permissions')!r}"
    )


def test_concurrency_serializes_per_ref_without_cancelling() -> None:
    """Runs queue per ref instead of cancelling one another."""
    concurrency = _load().get("concurrency")
    assert isinstance(concurrency, dict), "the workflow must declare concurrency"
    assert concurrency.get("group") == "mutation-testing-${{ github.ref }}", (
        f"concurrency.group must key on the triggering ref, got "
        f"{concurrency.get('group')!r}"
    )
    assert concurrency.get("cancel-in-progress") is False, (
        f"concurrency.cancel-in-progress must be false, got "
        f"{concurrency.get('cancel-in-progress')!r}"
    )


def test_triggers_keep_schedule_and_plain_dispatch() -> None:
    """The daily schedule stays; dispatch declares no inputs."""
    triggers = _triggers(_load())
    schedule = triggers.get("schedule")
    assert schedule == [{"cron": "20 8 * * *"}], (
        f"on.schedule must be the daily 08:20 UTC cron, got {schedule!r}"
    )
    assert "workflow_dispatch" in triggers, "on.workflow_dispatch is missing"
    dispatch = triggers.get("workflow_dispatch") or {}
    inputs = dispatch.get("inputs") or {}
    assert not inputs, (
        f"on.workflow_dispatch must not declare inputs; the Actions "
        f"run-workflow control selects the ref, got {inputs!r}"
    )


def test_with_block_is_exactly_the_documented_configuration() -> None:
    """The caller passes exactly the flat-layout mutmut configuration."""
    with_block = _mutation_job(_load()).get("with")
    assert with_block == EXPECTED_WITH, (
        f"jobs.mutation-python.with must be exactly {EXPECTED_WITH!r} "
        "(flat cuprum/ layout: watch the package, strip no prefix, pin the "
        "mutmut release with the async-generator fix, and enable the shared "
        f"environment preflight), got {with_block!r}"
    )


def test_jobs_are_exactly_the_mutation_call_and_the_failure_reporter() -> None:
    """The workflow declares only the mutation job and its failure reporter."""
    job_names = set(_jobs(_load()))
    assert job_names == {"mutation-python", REPORT_FAILURE_JOB}, (
        "the workflow must declare exactly the mutation-python and "
        f"report-failure jobs, got {job_names!r}"
    )


def test_report_failure_needs_only_the_mutation_job() -> None:
    """The reporter waits on mutation-python and nothing else."""
    needs = _report_failure_job(_load()).get("needs")
    assert needs == ["mutation-python"], (
        f"jobs.report-failure.needs must be exactly ['mutation-python'], got {needs!r}"
    )


def test_report_failure_runs_only_for_a_scheduled_failure() -> None:
    """The guard keeps always(), schedule-only, and failure detection intact."""
    condition = _report_failure_job(_load()).get("if")
    assert isinstance(condition, str), (
        f"jobs.report-failure.if must be a string expression, got {condition!r}"
    )
    guard = normalized(condition)
    assert guard == EXPECTED_REPORT_FAILURE_IF, (
        "jobs.report-failure.if must be the complete normalized guard "
        f"{EXPECTED_REPORT_FAILURE_IF!r}, got {guard!r}"
    )


def test_report_failure_permissions_are_exactly_issue_write() -> None:
    """The reporter may write issues and nothing else."""
    permissions = _report_failure_job(_load()).get("permissions")
    assert permissions == {"issues": "write"}, (
        "jobs.report-failure.permissions must be exactly {'issues': 'write'}, "
        f"got {permissions!r}"
    )


def test_report_failure_concurrency_serializes_without_cancelling() -> None:
    """The reporter uses its own non-cancelling concurrency group."""
    concurrency = _report_failure_job(_load()).get("concurrency")
    assert isinstance(concurrency, dict), (
        f"jobs.report-failure.concurrency must be a mapping, got {concurrency!r}"
    )
    assert set(concurrency) == {"group", "cancel-in-progress"}, (
        "jobs.report-failure.concurrency must declare exactly group and "
        f"cancel-in-progress, got {sorted(concurrency)!r}"
    )
    group = concurrency.get("group")
    assert group == EXPECTED_REPORT_FAILURE_CONCURRENCY_GROUP, (
        f"jobs.report-failure.concurrency.group must be "
        f"{EXPECTED_REPORT_FAILURE_CONCURRENCY_GROUP!r}, got {group!r}"
    )
    cancel_in_progress = concurrency.get("cancel-in-progress")
    assert cancel_in_progress is False, (
        "jobs.report-failure.concurrency.cancel-in-progress must be the boolean "
        f"false, got {cancel_in_progress!r}"
    )


def test_report_failure_action_is_pinned_to_a_commit_sha() -> None:
    """The reporter calls report-scheduled-failure at a full commit SHA."""
    matching = [
        step
        for step in _report_failure_steps(_load())
        if isinstance(step.get("uses"), str)
        and step["uses"].partition("@")[0] == REPORT_SCHEDULED_FAILURE_PATH
    ]
    assert len(matching) == 1, (
        "jobs.report-failure must invoke "
        f"{REPORT_SCHEDULED_FAILURE_PATH} exactly once, found {len(matching)}"
    )
    uses = matching[0].get("uses")
    assert uses_shared_action(uses, REPORT_SCHEDULED_FAILURE), (
        "jobs.report-failure must pin "
        f"{REPORT_SCHEDULED_FAILURE_PATH} to a full 40-character lowercase "
        f"hex commit SHA (not a branch or tag), got {uses!r}"
    )
