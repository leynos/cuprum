"""Externally supervised runs of the concurrent live-byte drain scenarios.

Each scenario runs in its own interpreter, in its own POSIX session, under a
hard deadline. The sequential-reader negative control is asserted to be *killed*
by that deadline: that is the evidence the concurrent scenarios are meaningful,
because it proves the child's progress genuinely depends on both streams being
serviced rather than on timing or a large pipe.
"""

from __future__ import annotations

import pytest

from tests.helpers.supervised_scenario import run_scenario

#: The scenarios that must complete inside the supervisor's deadline.
_DRAIN_SCENARIOS = (
    "drain_both_consumers",
    "drain_large_simultaneous",
    "drain_stdout_first_child",
    "drain_one_consumer",
    "drain_omitted_consumers",
    "drain_with_full_capture",
)


@pytest.mark.timeout(60)
@pytest.mark.parametrize("name", _DRAIN_SCENARIOS)
def test_drain_scenario_completes(name: str) -> None:
    """Every concurrent-drain scenario finishes within the watchdog."""
    result = run_scenario(name, timeout=30.0)
    assert result.ok, (
        f"scenario {name} failed "
        f"(timed_out={result.timed_out}, returncode={result.returncode})\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


@pytest.mark.timeout(60)
def test_a_sequential_reader_is_killed_by_the_deadline() -> None:
    """The guide's old read order cannot finish the child; the supervisor kills it.

    This is the regression the issue reports, expressed as the *control* rather
    than as a passing test: a correct implementation cannot make this scenario
    succeed, and a change that let it succeed would mean the child no longer
    depends on both streams and the concurrent cases had stopped proving
    anything.
    """
    result = run_scenario("sequential_reader_blocks", timeout=10.0)
    assert result.timed_out, (
        "the sequential reader must be killed by the deadline; "
        f"it exited with {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "SEQUENTIAL-CONTROL-READY" in result.stderr, (
        "the control must have reached its blocking read before the deadline, "
        "or a slow start would pass for the deadlock; "
        f"stderr was:\n{result.stderr}"
    )
