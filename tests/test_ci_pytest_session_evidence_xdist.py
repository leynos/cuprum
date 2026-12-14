"""Hold the session-evidence plugin to its one-record promise under xdist.

The plugin describes one pytest invocation, and an invocation that distributes
work over `pytest-xdist` workers is still one invocation. Collecting evidence
from a harness that ADR-0030 compares between layouts is only useful if the
serial and parallel layouts produce the same shape of record: one file, one
entry per collected node, and no multiplicity that came from the number of
workers rather than from the suite.

The end-to-end test drives a real `-n 2` session because the defect is a
process-boundary defect: a double would register itself in the controller and
prove nothing about what a worker does.
"""

from __future__ import annotations

import typing as typ

import pytest

from scripts.pytest_layout_session_adapter import (
    SessionIdentity,
    run_record_from_session,
)
from tests.helpers.pytest_session_collection import CollectionTally
from tests.test_ci_pytest_session_evidence import (
    _only_record,
    _run,
    _write,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

#: The nested session starts a controller and two workers, so its own startup is
#: heavier than the suite-wide ``timeout = 30`` allows even before the child
#: session's work. ``_run`` already bounds that child at 180 seconds; giving the
#: test slightly more lets a slow worker hand-off fail as the child's timeout
#: rather than the outer one, which is the more useful diagnostic.
_NESTED_SESSION_TIMEOUT_SECONDS = 210

_TWO_TEST_SUITE = '''"""Two passing tests, so each worker collects a real session."""


def test_first() -> None:
    """Pass, so the record has one outcome per worker."""


def test_second() -> None:
    """Pass, so the record has a second node the workers also collect."""
'''


def test_a_worker_report_keeps_a_genuine_duplicate() -> None:
    """Count a node twice only when one report collected it twice.

    Every worker collects the whole session, so summing reports across workers
    would multiply each node by the worker count. Taking the largest count per
    node keeps a genuine duplicate — one report that collected the same node
    twice — while two workers reporting the same singleton node stay a
    singleton.
    """
    tally = CollectionTally()
    tally.add(["node", "node", "other"])
    tally.add(["node", "other"])

    assert tally.node_ids == ("node", "other"), (
        f"each node must be listed once, got {tally.node_ids}"
    )
    assert tally.counts == {"node": 2, "other": 1}, (
        f"a genuine duplicate must survive, got {tally.counts}"
    )


@pytest.mark.timeout(_NESTED_SESSION_TIMEOUT_SECONDS)
def test_an_xdist_session_writes_one_record_the_comparison_can_read(
    tmp_path: pth.Path,
) -> None:
    """Write one record, one entry per node, from a two-worker session.

    Two defects are covered because they are two ways to make the record
    unusable for ADR-0030's comparison: a worker writing its own file produces
    several records for one invocation, and the controller folding every
    worker's full ID list into `collected` makes each node look collected once
    per worker. Either one invalidates a serial-versus-parallel comparison.
    """
    suite = _write(tmp_path, "test_two.py", _TWO_TEST_SUITE)
    evidence_dir = tmp_path / "evidence"
    completed = _run(suite, evidence_dir, "-n", "2")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    record = _only_record(evidence_dir)
    expected = ["test_two.py::test_first", "test_two.py::test_second"]
    collected = typ.cast("list[str]", record["collected"])
    assert collected == expected, (
        f"one invocation must collect each node once, got {collected}"
    )
    assert len(collected) == len(set(collected)), (
        f"no worker may duplicate a node, got {collected}"
    )
    assert record["collected_counts"] == dict.fromkeys(expected, 1), (
        f"one worker's view of each node is the genuine count, got "
        f"{record['collected_counts']}"
    )
    assert set(typ.cast("dict[str, str]", record["outcomes"])) == set(expected), (
        "the controller must still see every node's outcome"
    )

    translated = run_record_from_session(
        record,
        SessionIdentity(
            run_id="xdist",
            layout="baseline",
            python_version="3.12",
            cache_state="warm",
        ),
    )
    assert translated.node_ids == tuple(expected), (
        f"the fidelity comparison must read one entry per node, got "
        f"{translated.node_ids}"
    )
