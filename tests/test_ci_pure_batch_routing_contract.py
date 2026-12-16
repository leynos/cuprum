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
from tests.helpers.makefile import variable_expansion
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


def _deselect_arguments() -> list[str]:
    """Return the `--deselect` arguments every loop session must carry.

    Each building unit module is also matched by the `cuprum/unittests/test_*.py`
    glob, so a loop session that did not drop it would run it beside the others
    again. The list is read from the Makefile rather than restated, so a change
    to it is a change to this expectation.

    Returns
    -------
    list of str
        The `--deselect` arguments, one module per pair, in selector order.
    """
    modules = variable_expansion("PYTEST_BUILDING_UNIT_TARGETS")
    return [word for module in modules for word in ("--deselect", module)]


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_pure_batches_run_under_the_pure_worker_defaults(tmp_path: Path) -> None:
    """Pure batches take four `loadfile` workers; other batches stay on `-n 0`."""
    pure = _pure_selectors()
    serial = _first(_SERIAL_GLOB)
    argvs = drive_batches(tmp_path, [*pure, serial])
    skips = _deselect_arguments()
    expected = [
        ["-v", "-n", "4", "--dist", "loadfile", *skips, target] for target in pure
    ]
    expected.append(["-v", "-n", "0", *skips, serial])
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
    skips = _deselect_arguments()
    expected = [
        ["-v", "-n", "2", "--dist", "load", *skips, pure],
        ["-v", "-n", "0", *skips, serial],
    ]
    assert argvs == expected, (
        f"the caller's worker count and distribution must reach pytest: {argvs!r}"
    )


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_building_unit_modules_run_in_one_serial_session_of_their_own(
    tmp_path: Path,
) -> None:
    """The three building modules must not take the xdist branch.

    `loadfile` keeps a module's tests together but does not keep a module to
    itself, so two of these modules could compile at once and race on the shared
    maturin staging directory (issue #799). They run together in one serial
    session, so the builds are ordered within one process rather than spread
    across workers, and the session deselects nothing it is meant to run.

    The case sets a non-zero `PYTEST_WORKERS`, which the driver otherwise pins
    to `0`. Without it, a recipe that read `PYTEST_WORKERS` for this session
    would record the same `-n 0` and pass, so the pin would be untested.
    """
    building = variable_expansion("PYTEST_BUILDING_UNIT_TARGETS")
    argvs = drive_batches(tmp_path, list(building), overrides=("PYTEST_WORKERS=4",))

    assert len(argvs) == 1, (
        "the building unit modules must run in exactly one session, not one "
        f"process each and not one per module; recorded: {argvs!r}"
    )
    assert argvs[0] == ["-v", "-n", "0", *building], (
        "the pinned building worker count must beat the caller's "
        "PYTEST_WORKERS, so the session stays serial; recorded: "
        f"{argvs!r}"
    )
