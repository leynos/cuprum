"""Standalone commands read end-of-file when no input source is supplied.

The contract under test is the default every non-pipeline entry point shares:
a command that supplies no stdin source and no explicit stdin target reads
zero bytes and sees end-of-file at once, whatever the enclosing process's
stdin is; and an explicit ``StdioTarget.inherit()`` is the only way to hand the
child the parent's stream.

The default cannot be verified from inside this process. The regression only
appears when the *parent's* stdin is an open pipe whose writer stays alive: a
child that inherited that pipe reads nothing and never sees end-of-file. So
each case runs its scenario in a supervised interpreter that replaces its own
descriptor 0 with a pipe it holds open. That is why these cases delegate to
:mod:`tests.helpers.stdin_default_scenarios` and
:mod:`tests.helpers.stdin_entrypoint_scenarios` rather than calling the API
here.

The supervisor runs the scenario in its own session under an independent
deadline, so a regression fails promptly instead of hanging the suite behind
pytest's own timeout, and it cannot leave a child behind.
"""

from __future__ import annotations

import pytest

from tests.helpers.supervised_scenario import ScenarioResult, run_scenario

#: The modules the supervised interpreter dispatches to, by scenario name.
_DEFAULT_MODULE = "tests.helpers.stdin_default_scenarios"
_ENTRYPOINT_MODULE = "tests.helpers.stdin_entrypoint_scenarios"

#: The supervisor's outer deadline. Well above every scenario's own inner
#: deadline, so a scenario that reports a failure has done so on its own terms;
#: a scenario that hangs is killed with its session.
_OUTER_DEADLINE_S = 45.0


def _run(module: str, name: str) -> ScenarioResult:
    """Run one parent-stdin scenario under the supervisor's deadline."""
    return run_scenario(name, timeout=_OUTER_DEADLINE_S, module=module)


def _assert_scenario_ok(result: ScenarioResult) -> None:
    """Fail with the scenario's own output when it did not succeed."""
    assert result.ok, (
        f"scenario {result.name!r} did not succeed (returncode="
        f"{result.returncode}, timed_out={result.timed_out}); the scenario "
        f"reported:\n{result.stdout}\n{result.stderr}"
    )


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("default_reads_eof", id="omitted"),
        pytest.param("explicit_none_reads_eof", id="explicit-none"),
    ],
)
def test_omitted_input_reads_end_of_file(name: str) -> None:
    """Omitted input, or ``stdin=None``, reads zero bytes and sees EOF."""
    _assert_scenario_ok(_run(_DEFAULT_MODULE, name))


def test_explicit_inheritance_delivers_the_parent_bytes() -> None:
    """``StdioTarget.inherit()`` still passes the parent's stdin through."""
    _assert_scenario_ok(_run(_DEFAULT_MODULE, "explicit_inheritance"))


def test_the_default_consumes_nothing_from_the_parent() -> None:
    """A default run leaves the parent's bytes for a later inherited run."""
    _assert_scenario_ok(_run(_DEFAULT_MODULE, "default_consumes_nothing"))


def test_capture_and_echo_do_not_change_the_default() -> None:
    """Capture and echo settings leave the default reading zero bytes."""
    _assert_scenario_ok(_run(_DEFAULT_MODULE, "output_settings"))


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("run_reads_eof", id="run"),
        pytest.param("run_bytes_reads_eof", id="run-bytes"),
        pytest.param("run_sync_reads_eof", id="run-sync"),
        pytest.param("run_bytes_sync_reads_eof", id="run-bytes-sync"),
        pytest.param("lines_reads_eof", id="lines"),
        pytest.param("start_reads_eof", id="start"),
        pytest.param("start_bytes_reads_eof", id="start-bytes"),
    ],
)
def test_every_entry_point_reads_end_of_file(name: str) -> None:
    """Every standalone entry point resolves the same stdin default."""
    _assert_scenario_ok(_run(_ENTRYPOINT_MODULE, name))


def test_a_pipeline_head_reads_end_of_file_under_a_held_open_parent() -> None:
    """The pipeline head reads zero bytes even when the parent pipe stays open."""
    _assert_scenario_ok(_run(_ENTRYPOINT_MODULE, "pipeline_head_reads_eof"))
