"""Shared pytest configuration and helpers for Cuprum unit tests.

The module imports hypothesis_crosshair_provider so Hypothesis can use the
CrossHair backend, registers the local ``crosshair`` Hypothesis profile, and
declares the matching pytest marker for symbolic helper-property checks.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import typing as typ

import hypothesis_crosshair_provider  # ruff: ignore[unused-import]  # Registers CrossHair backend provider on import.
import pytest
from hypothesis import settings

from benchmarks.benchmark_profile import BENCHMARK_PROFILE_VERSION
from benchmarks.pipeline_throughput_scenarios import (
    CI_RATCHET_WORKER_ITERATIONS as WORKER_ITERATIONS,
)
from benchmarks.ratchet_history import BaselineHistory, HistorySample
from cuprum import ECHO, Program, sh
from tests.helpers.catalogue import python_catalogue

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth
    import re

    from cuprum.sh import Pipeline

settings.register_profile(
    "crosshair",
    settings(backend="crosshair", deadline=None, derandomize=True, max_examples=50),
)

_VOLATILE_KEYS: frozenset[str] = frozenset({
    "sha256",
    "wall_time_seconds",
    "lock_wait_seconds",
    "duration_seconds",
    "output_bytes",
    "fixture_path",
    "wrapped_fixture_path",
    "output_dir",
    "profile_dir",
    "worker_command",
})

#: The CI ratchet's sampling protocol. The iteration count is imported under
#: this name rather than rebound from the scenario module's constant: it is the
#: value the CLI records and the workflow passes, and a fixture that named a
#: different one would describe a run the gate cannot make. The scenario label
#: and the iteration count are what fixtures record beside
#: `BENCHMARK_PROFILE_VERSION`, which is the whole comparability key; a fixture
#: naming a payload tier the gate no longer measures describes a run that
#: cannot happen (issue #219).
SCENARIO = "ratchet-single-nocb"
TYPICAL_RATIOS = (1.013, 1.001, 1.069, 0.916, 1.105)


class ScenarioPayload(typ.TypedDict):
    """One planned backend scenario fixture entry."""

    name: str
    backend: str


class PlanPayload(typ.TypedDict):
    """Dry-run plan fixture payload."""

    benchmark_profile_version: str
    worker_iterations: int
    scenarios: list[ScenarioPayload]


class ResultPayload(typ.TypedDict):
    """One Hyperfine result fixture entry."""

    command: str
    mean: float


class ThroughputPayload(typ.TypedDict):
    """Hyperfine throughput fixture payload."""

    results: list[ResultPayload]


def benchmark_run_payloads(
    ratios: cabc.Mapping[str, float], *, worker_iterations: int = WORKER_ITERATIONS
) -> tuple[PlanPayload, ThroughputPayload]:
    """Build matching dry-run and Hyperfine payloads for scenario ratios.

    Parameters
    ----------
    ratios : collections.abc.Mapping[str, float]
        Comparison identifiers and their desired Rust-to-Python mean ratios.
    worker_iterations : int
        Positive worker count recorded in the generated plan; defaults to the
        CI ratchet's `WORKER_ITERATIONS`, so a plan fixture and a history
        fixture built side by side stay comparable and actually exercise the
        window rather than the fallback baseline.

    Returns
    -------
    tuple[PlanPayload, ThroughputPayload]
        Matching dry-run plan and Hyperfine throughput payloads.
    """
    scenarios: list[ScenarioPayload] = []
    results: list[ResultPayload] = []
    for scenario, ratio in sorted(ratios.items()):
        python_scenario: ScenarioPayload = {
            "name": f"python-{scenario}",
            "backend": "python",
        }
        rust_scenario: ScenarioPayload = {
            "name": f"rust-{scenario}",
            "backend": "rust",
        }
        scenarios.extend((python_scenario, rust_scenario))
        python_result: ResultPayload = {
            "command": f"python-{scenario}",
            "mean": 1.0,
        }
        rust_result: ResultPayload = {
            "command": f"rust-{scenario}",
            "mean": ratio,
        }
        results.extend((python_result, rust_result))
    return (
        {
            "benchmark_profile_version": BENCHMARK_PROFILE_VERSION,
            "worker_iterations": worker_iterations,
            "scenarios": scenarios,
        },
        {"results": results},
    )


def _write_json(*, tmp_path: pth.Path, filename: str, payload: object) -> pth.Path:
    """Write one JSON fixture payload."""
    path = tmp_path / filename
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture
def candidate_artefacts(tmp_path: pth.Path) -> tuple[pth.Path, pth.Path]:
    """Write one matching candidate plan and throughput artefact pair."""
    plan, throughput = benchmark_run_payloads({SCENARIO: 1.0})
    return (
        _write_json(
            tmp_path=tmp_path,
            filename="candidate-plan.json",
            payload=plan,
        ),
        _write_json(
            tmp_path=tmp_path,
            filename="candidate-throughput.json",
            payload=throughput,
        ),
    )


@pytest.fixture
def identity_pipeline() -> tuple[Pipeline, frozenset[Program]]:
    """Build a pipeline and allowlist for forwarding captured text."""
    catalogue, python_program = python_catalogue()
    python = sh.make(python_program, catalogue=catalogue)
    echo = sh.make(ECHO)
    pipeline = echo("-n", "echoed") | python(
        "-c",
        "import sys; sys.stdout.write(sys.stdin.read())",
    )
    return pipeline, frozenset([ECHO, python_program])


@pytest.fixture
def pipe_write_fd() -> cabc.Iterator[int]:
    """Yield the write end of a fresh pipe and close both ends afterwards."""
    with contextlib.ExitStack() as stack:
        read_fd, write_fd = os.pipe()
        stack.callback(os.close, read_fd)
        stack.callback(os.close, write_fd)
        yield write_fd


def _sample(
    ratio: float,
    *,
    profile_version: str = BENCHMARK_PROFILE_VERSION,
    worker_iterations: int = WORKER_ITERATIONS,
    run_id: str = "1",
) -> HistorySample:
    """Return one configurable main-branch ratio sample."""
    return HistorySample(
        commit="0" * 40,
        run_id=run_id,
        benchmark_profile_version=profile_version,
        worker_iterations=worker_iterations,
        ratios={SCENARIO: ratio},
    )


def _history(*ratios: float) -> BaselineHistory:
    """Return an oldest-first baseline history for ``ratios``."""
    return BaselineHistory(
        samples=tuple(
            _sample(ratio, run_id=str(index)) for index, ratio in enumerate(ratios)
        )
    )


def redact(obj: object, keys: frozenset[str] = _VOLATILE_KEYS) -> object:
    """Recursively replace the values of nominated keys with '<redacted>'.

    Parameters
    ----------
    obj : object
        The recursively traversed value; only dictionaries and lists are
        copied recursively, while non-container values are returned
        unchanged.
    keys : frozenset[str]
        Dictionary-key names whose associated values are replaced with
        ``"<redacted>"``; defaults to ``_VOLATILE_KEYS``.

    Returns
    -------
    object
        A recursively copied dictionary or list with nominated keys redacted,
        or the original non-container value unchanged.
    """
    if isinstance(obj, dict):
        return {
            k: "<redacted>" if k in keys else redact(v, keys) for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact(item, keys) for item in obj]
    return obj


def pytest_configure(config: pytest.Config) -> None:
    """Register local pytest markers."""
    config.addinivalue_line(
        "markers",
        "crosshair: property tests suitable for Hypothesis' CrossHair backend",
    )


@pytest.fixture
def failing_redaction_substitution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install a rule failure that embeds its input in the original exception."""

    def fail_match(
        _pattern: re.Pattern[str], value: str
    ) -> tuple[tuple[int, int], ...]:
        """Model a rule whose exception embeds its input."""
        raise ValueError(value)

    monkeypatch.setattr("cuprum.redaction._pattern_match_spans", fail_match)


@pytest.fixture
def socket_pair() -> cabc.Iterator[tuple[socket.socket, socket.socket]]:
    """Yield a connected socket pair that closes both ends on teardown."""
    parent, child = socket.socketpair()
    with parent, child:
        yield parent, child
