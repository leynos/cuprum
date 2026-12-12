"""Hold `make test-python` to its worker routing for the three pure batches.

The in-package unit tests, the `tests/test_ci_*` workflow contracts and the
`tests/behaviour` modules build nothing, so the recipe runs them under xdist
with `PYTEST_PURE_WORKERS` and `--dist $(PYTEST_PURE_DIST)`. Every other batch
keeps `PYTEST_WORKERS` and no `--dist` option, because those batches compile
and would contend on one Cargo lock. A green suite says nothing about which
branch a batch took, so the recipe is driven with the stubbed `uv` from
`tests/helpers/pytest_colour_gate.py` and the recorded arguments are read.

The defaults are checked by driving the recipe without overriding them, so a
change to either default fails here without this module restating its text.
"""

from __future__ import annotations

import typing as typ

import pytest

from tests.helpers.docs import repo_root
from tests.helpers.pytest_colour_gate import (
    GATE_TIMEOUT_SECONDS,
    drive_batches,
    gate_skip_reason,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

_SKIP_REASON = gate_skip_reason()

pytestmark = pytest.mark.skipif(bool(_SKIP_REASON), reason=_SKIP_REASON or "drivable")

#: One real module per batch, found by glob so a rename cannot strand the case.
_PURE_DIRECTORIES = ("cuprum/unittests", "tests/behaviour")
_PURE_CONTRACT_GLOB = "tests/test_ci_*.py"
_SERIAL_GLOB = "scripts/tests/test_*.py"


def _first(pattern: str) -> str:
    """Return the first repository-relative path matching a glob."""
    root = repo_root()
    matches = sorted(root.glob(pattern))
    assert matches, f"no module matches {pattern!r}; the batch routing has no probe"
    return matches[0].relative_to(root).as_posix()


def _pure_selectors() -> list[str]:
    """Return one real module from each pure batch."""
    return [
        *(_first(f"{directory}/test_*.py") for directory in _PURE_DIRECTORIES),
        _first(_PURE_CONTRACT_GLOB),
    ]


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_pure_batches_run_under_the_pure_worker_defaults(tmp_path: Path) -> None:
    """Pure batches take four `loadfile` workers; other batches stay on `-n 0`."""
    pure = _pure_selectors()
    serial = _first(_SERIAL_GLOB)
    argvs = drive_batches(tmp_path, [*pure, serial])
    expected = [["-v", "-n", "4", "--dist", "loadfile", target] for target in pure]
    expected.append(["-v", "-n", "0", serial])
    assert argvs == expected, (
        "pure batches must run with the pure worker count and distribution, "
        f"and the rest with PYTEST_WORKERS and no --dist; recorded: {argvs!r}"
    )


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_zero_pure_workers_runs_the_pure_batches_serially(tmp_path: Path) -> None:
    """`PYTEST_PURE_WORKERS=0` is the documented serial opt-out."""
    pure = _pure_selectors()
    argvs = drive_batches(tmp_path, pure, overrides=("PYTEST_PURE_WORKERS=0",))
    assert [argv[:3] for argv in argvs] == [["-v", "-n", "0"]] * len(pure), (
        f"every pure batch must run with -n 0 when opted out; recorded: {argvs!r}"
    )


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_pure_batches_follow_the_caller_distribution(tmp_path: Path) -> None:
    """`PYTEST_PURE_DIST` reaches pytest for the pure batches only."""
    pure = _pure_selectors()[0]
    serial = _first(_SERIAL_GLOB)
    argvs = drive_batches(
        tmp_path,
        [pure, serial],
        overrides=("PYTEST_PURE_WORKERS=2", "PYTEST_PURE_DIST=load"),
    )
    expected = [
        ["-v", "-n", "2", "--dist", "load", pure],
        ["-v", "-n", "0", serial],
    ]
    assert argvs == expected, (
        f"the caller's worker count and distribution must reach pytest: {argvs!r}"
    )
