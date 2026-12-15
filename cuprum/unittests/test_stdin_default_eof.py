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

Every case runs on both direct spawn routes: the ``wait4`` reaper and
asyncio's ``create_subprocess_exec`` transport. The route is selected in the
scenario's environment and the scenario reports which one it actually took, so
an arm whose selection did not reach the dispatch fails rather than passing as
evidence about the route the host preferred. The ``wait4`` arm skips where the
host has no ``os.wait4``.
"""

from __future__ import annotations

import pytest

from cuprum import _wait4_spawn
from tests.helpers.supervised_scenario import ScenarioResult, run_scenario

#: The modules the supervised interpreter dispatches to, by scenario name.
_DEFAULT_MODULE = "tests.helpers.stdin_default_scenarios"
_ENTRYPOINT_MODULE = "tests.helpers.stdin_entrypoint_scenarios"

#: The supervisor's outer deadline. Well above every scenario's own inner
#: deadline, so a scenario that reports a failure has done so on its own terms;
#: a scenario that hangs is killed with its session.
_OUTER_DEADLINE_S = 45.0

#: The environment variable and value that force the asyncio spawn route in a
#: scenario. It matches the live-byte scenarios' own convention.
_WAIT_ROUTE_ENV = "CUPRUM_LIVE_SCENARIO_WAIT_ROUTE"
_FALLBACK_ROUTE = "fallback"

_WAIT4 = "wait4"
_ASYNCIO = "asyncio"


@pytest.fixture(params=[_WAIT4, _ASYNCIO], ids=[_WAIT4, _ASYNCIO])
def spawn_route(request: pytest.FixtureRequest) -> str:
    """Select a direct spawn route and report the one the scenario must take.

    Returns
    -------
    str
        ``"wait4"`` or ``"asyncio"``, the route this case requires.
    """
    route: str = request.param
    if route == _WAIT4 and not _wait4_spawn.wait4_resource_measurement_available():
        pytest.skip("os.wait4 and waitstatus_to_exitcode are unavailable here")
    return route


def _run(module: str, name: str, route: str) -> ScenarioResult:
    """Run one scenario under the supervisor, selecting *route*."""
    env = {_WAIT_ROUTE_ENV: _FALLBACK_ROUTE} if route == _ASYNCIO else None
    return run_scenario(
        name,
        timeout=_OUTER_DEADLINE_S,
        env=env,
        module=module,
    )


def _assert_scenario_ok(result: ScenarioResult, route: str) -> None:
    """Fail with the scenario's own output when it did not succeed as asked."""
    assert result.ok, (
        f"scenario {result.name!r} did not succeed on the {route} route "
        f"(returncode={result.returncode}, timed_out={result.timed_out}); the "
        f"scenario reported:\n{result.stdout}\n{result.stderr}"
    )
    assert f"route={route}" in result.stdout, (
        f"scenario {result.name!r} was asked for the {route} route but did not "
        f"report taking it; it printed:\n{result.stdout}\n{result.stderr}"
    )


def _case(
    module: str,
    name: str,
    route: str,
) -> None:
    """Run one case and assert it succeeded on the requested route."""
    _assert_scenario_ok(_run(module, name, route), route)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("default_reads_eof", id="omitted"),
        pytest.param("explicit_none_reads_eof", id="explicit-none"),
    ],
)
def test_omitted_input_reads_end_of_file(name: str, spawn_route: str) -> None:
    """Omitted input, or ``stdin=None``, reads zero bytes and sees EOF."""
    _case(_DEFAULT_MODULE, name, spawn_route)


def test_explicit_inheritance_delivers_the_parent_bytes(spawn_route: str) -> None:
    """``StdioTarget.inherit()`` still passes the parent's stdin through."""
    _case(_DEFAULT_MODULE, "explicit_inheritance", spawn_route)


def test_the_default_consumes_nothing_from_the_parent(spawn_route: str) -> None:
    """A default run leaves the parent's bytes for a later inherited run."""
    _case(_DEFAULT_MODULE, "default_consumes_nothing", spawn_route)


def test_capture_and_echo_do_not_change_the_default(spawn_route: str) -> None:
    """Capture and echo settings leave the default reading zero bytes."""
    _case(_DEFAULT_MODULE, "output_settings", spawn_route)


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
def test_every_entry_point_reads_end_of_file(name: str, spawn_route: str) -> None:
    """Every standalone entry point resolves the same stdin default."""
    _case(_ENTRYPOINT_MODULE, name, spawn_route)


def test_a_pipeline_head_reads_end_of_file(spawn_route: str) -> None:
    """The pipeline head reads zero bytes even when the parent pipe stays open."""
    _case(_ENTRYPOINT_MODULE, "pipeline_head_reads_eof", spawn_route)
