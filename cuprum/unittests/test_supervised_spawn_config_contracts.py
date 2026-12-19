"""Spawn-configuration and forced-request contracts for the supervised route.

Two decisions are easy to get wrong and hard to see in a whole-run test: the
supervised spawn config must leave the startup deadline unset when the caller
configured no timeout, and the supervisor's forced-cleanup predicate must
ignore everything that is not an explicit forced request. Both are pinned here
directly rather than through a spawned supervisor.
"""

from __future__ import annotations

import sys
import time

import pytest

from cuprum import (
    ExecutionContext,
    ProcessGroupPolicy,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    ScopeConfig,
    scoped,
    sh,
)
from cuprum._pipeline_types import _ExecutionHooks, _StageObservation
from cuprum._stdio_plan import _resolve_stdio
from cuprum._subprocess_spawn import _SubprocessExecution
from cuprum._subprocess_spawn_config import supervised_spawn_config
from cuprum._supervisor_control import _force_requested
from cuprum.unittests._supervisor_review_support import _linux_only, _posix_only

pytestmark = _posix_only


def _execution(timeout: float | None) -> _SubprocessExecution:
    """Return a supervised execution bundle carrying *timeout*.

    Built through the real bundle and observation rather than a
    ``SimpleNamespace``: the config reads ``ctx``, ``observation``, ``stdio``,
    and ``process_group`` from it, so a stand-in that drifts from the real shape
    would let the test pass against a bundle production never builds.

    Returns
    -------
    _SubprocessExecution
        A bundle whose deadline is only what *timeout* implies.
    """
    catalogue, program = _spawn_config_catalogue()
    with scoped(ScopeConfig(allowlist=catalogue.allowlist)):
        command = sh.make(program, catalogue=catalogue)("--version")
    return _SubprocessExecution(
        cmd=command,
        ctx=ExecutionContext(process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS),
        capture_stdout=None,
        capture_stderr=None,
        echo_stdout=False,
        echo_stderr=False,
        max_echo_line_bytes=None,
        sink_session=None,
        timeout=timeout,
        observation=_StageObservation(
            cmd=command,
            hooks=_ExecutionHooks(
                before_hooks=(),
                after_hooks=(),
                observe_hooks=(),
            ),
            tags={},
            cwd=None,
            env_overlay=None,
            pending_tasks=[],
            wall_clock=time.monotonic,
        ),
        stdio=_resolve_stdio(None, RunOutputOptions(capture=False, echo=False)),
        started_at=100.0,
        process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
    )


def _spawn_config_catalogue() -> tuple[ProgramCatalogue, Program]:
    """Return a catalogue and program for the bundle's command."""
    catalogue = ProgramCatalogue.from_programs(sys.executable, name="spawn-config")
    program = Program(sys.executable)
    return catalogue, program


@_linux_only
def test_no_configured_timeout_leaves_the_startup_deadline_unset() -> None:
    """A run without a timeout must not invent a supervisor startup deadline.

    The config's deadline is the run's own; a synthetic one here would make the
    handshake expire a run the caller never bounded.
    """
    config = supervised_spawn_config(_execution(timeout=None), {})

    assert config.deadline is None, (
        f"an unbounded run must have no startup deadline; got {config.deadline!r}"
    )
    assert config.configured_timeout is None, (
        "the configured timeout must stay unset for an unbounded run"
    )


@_linux_only
def test_a_configured_timeout_measures_the_deadline_from_the_run_start() -> None:
    """The deadline is the run's start plus its timeout, not a fresh duration."""
    config = supervised_spawn_config(_execution(timeout=4.0), {})

    assert config.deadline == pytest.approx(104.0), (
        f"the deadline must be measured from the run's start; got {config.deadline!r}"
    )


def test_a_forced_request_is_detected() -> None:
    """An explicit forced terminate request asks for immediate cleanup."""
    messages = [
        {"type": "terminate", "force": False},
        {"type": "terminate", "force": True},
    ]

    assert _force_requested(messages), (
        "a forced terminate among the received messages must be detected"
    )


def test_a_graceful_request_is_not_forced() -> None:
    """A graceful request, and anything else, is not an immediate cleanup."""
    messages = [
        {"type": "terminate", "force": False},
        {"type": "started", "pid": 1},
        {"type": "terminate"},
    ]

    assert not _force_requested(messages), (
        "only an explicit forced request may be treated as immediate cleanup"
    )
    assert not _force_requested([]), "no messages cannot request forced cleanup"
