"""Hold `make test` to the colour environment it pins for every pytest session.

`make test` runs the Python suite as a sequence of pytest sessions and stops at
the first failing one. CPython 3.14 and later colour `argparse` help when the
environment asks for it, so a test that compares captured help text with plain
prose fails under `FORCE_COLOR=1`, and that one failure hides every later
session. The gate therefore removes the force variables and exports a no-colour
policy before each session.

The recipes are driven rather than read, because a prefix that no recipe calls
is a policy that never applies. `tests/helpers/pytest_colour_gate.py` holds the
stubbed-`uv` machinery that records each session and its ordinary child; this
module holds the assertions. One case overrides `PYTEST` on the command line:
the prefix deliberately lives outside that variable, and a caller override must
not be able to drop it. See "Colour environment for the test gate" in
`docs/developers-guide.md`.
"""

from __future__ import annotations

import typing as typ

import pytest

from tests.helpers.pytest_colour_gate import (
    GATE_TIMEOUT_SECONDS,
    HOSTILE_COLOUR_ENVIRONMENT,
    assert_policy,
    drive_gate,
    gate_skip_reason,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

#: The bootstrap session's own module, run by `test-selection`.
_SELECTION_MODULE = "tests/test_ci_test_selection_contract.py"

_SKIP_REASON = gate_skip_reason()

pytestmark = pytest.mark.skipif(bool(_SKIP_REASON), reason=_SKIP_REASON or "drivable")


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
@pytest.mark.parametrize(
    "override_pytest",
    [
        pytest.param(False, id="makefile-pytest"),
        pytest.param(True, id="pytest-override"),
    ],
)
def test_every_python_gate_session_pins_colour(
    tmp_path: Path, override_pytest: bool
) -> None:
    """Each session, and its children, see one no-colour policy.

    The expected call sequence is exact rather than a set: the bootstrap
    selector check runs first, then one individual invocation, then one grouped
    `--dist loadgroup` invocation, then the building unit modules' serial
    session. A prefix that reached only some of them, or a recipe that stopped
    running one, changes the sequence and fails here.
    """
    records, selectors = drive_gate(tmp_path, override_pytest=override_pytest)
    expected = [
        [_SELECTION_MODULE],
        [
            "-v",
            "-n",
            "0",
            "--deselect",
            str(selectors.grouped),
            "--deselect",
            str(selectors.building),
            str(selectors.individual),
        ],
        ["-v", "-n", "0", "--dist", "loadgroup", str(selectors.grouped)],
        ["-v", "-n", "0", str(selectors.building)],
    ]
    assert [record["argv"] for record in records] == expected, (
        "the gate must run the bootstrap, individual, grouped and building "
        "sessions in that order; recorded: "
        f"{[record['argv'] for record in records]!r}"
    )
    for index, record in enumerate(records):
        assert_policy(record["environment"], subject=f"session {index} environment")
        assert_policy(record["child"], subject=f"session {index} child environment")


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_the_building_session_ignores_the_caller_worker_count(tmp_path: Path) -> None:
    """The pinned building worker count must beat a non-zero `PYTEST_WORKERS`.

    CI passes `PYTEST_WORKERS=auto`, and the building session runs alone so its
    builds are ordered. A recipe that read `PYTEST_WORKERS` there would fan the
    three modules out again and restore the race issue #799 measured. With the
    caller's value at four, only the pinned variable can produce `-n 0`, so this
    case fails if the recipe stops reading it.
    """
    records, selectors = drive_gate(tmp_path, override_pytest=False, workers=4)
    # Session 0 is the bootstrap selector check, which takes no worker flag at
    # all. The remaining two before the building session are the loop and the
    # grouped command, and both must follow the caller's four workers.
    sessions = [record["argv"] for record in records]
    followed = ("-v", "-n", "4")
    building_argv = sessions[-1]

    assert len(sessions) == 4, (
        f"the run must still start four sessions; recorded: {sessions!r}"
    )
    assert tuple(building_argv[:3]) == ("-v", "-n", "0"), (
        "the building session must ignore the caller's worker count and stay "
        f"serial; recorded: {building_argv!r}"
    )
    for index in (1, 2):
        assert tuple(sessions[index][:3]) == followed, (
            f"session {index} must follow the caller's four workers; "
            f"recorded: {sessions[index]!r}"
        )
    assert building_argv[-1] == str(selectors.building), (
        "the building session must run the building selector; recorded: "
        f"{building_argv!r}"
    )


@pytest.mark.timeout(GATE_TIMEOUT_SECONDS + 30)
def test_the_documented_opt_out_keeps_the_gate_runnable(tmp_path: Path) -> None:
    """`PYTEST_COLOUR_ENV=` must skip the policy without breaking the shell.

    The recipes separate the prologue from their first command with `;`, so an
    empty expansion would leave a leading separator and stop the gate before
    pytest starts. The recorded sessions prove the gate ran, and the inherited
    hostile environment proves the opt-out actually skipped the policy rather
    than applying it and merely surviving. Every session and its ordinary child
    is checked, because a fallback wired into only one recipe would still be
    caught by that recipe's own record.
    """
    records, _selectors = drive_gate(tmp_path, override_pytest=False, opt_out=True)

    assert len(records) == 4, (
        "the opt-out must still run the bootstrap, individual, grouped and "
        f"building sessions; recorded {len(records)}: {[r['argv'] for r in records]!r}"
    )
    for index, record in enumerate(records):
        for surface in ("environment", "child"):
            observed = record[surface]
            for variable, value in HOSTILE_COLOUR_ENVIRONMENT.items():
                assert observed[variable] == value, (
                    f"the opt-out must leave session {index} {surface} with the "
                    f"caller's {variable}={value!r}; got {observed[variable]!r}"
                )
