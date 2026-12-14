"""Contract tests for translating session evidence into run records.

The plugin writes session documents and the offline analysis reads run
records, so the adapter is the one place their two shapes meet. These tests
pin that translation: the genuine collection multiplicity must survive, and a
document whose counts cannot be trusted must be refused rather than read as
complete evidence. They live apart from the CLI tests because they exercise the
adapter boundary directly, with no command line in the way.
"""

from __future__ import annotations

import pytest

from scripts.pytest_layout_loader import EvidenceError
from scripts.pytest_layout_session_adapter import (
    SessionIdentity,
    run_record_from_session,
)


def _identity() -> SessionIdentity:
    """Return the workflow facts a produced session needs, minus timings."""
    return SessionIdentity(
        run_id="r1", layout="baseline", python_version="3.12", cache_state="warm"
    )


def _v2_session(counts: dict[str, int]) -> dict[str, object]:
    """Return one version 2 session document with the given counts."""
    return {
        "schema_version": 2,
        "collected": sorted(counts),
        "collected_counts": counts,
        "outcomes": dict.fromkeys(counts, "passed"),
        "skip_reasons": {},
        "xfail_reasons": {},
        "exit_status": 0,
    }


def test_a_session_record_becomes_a_run_record() -> None:
    """Translate a produced session document into a run record.

    A node collected twice survives as two entries, and the outcome, skip and
    xfail mappings reach the record, so nothing the analysis reads is lost in
    translation.
    """
    session = {
        "collected": ["a", "a", "b"],
        "outcomes": {"a": "passed", "b": "skipped"},
        "skip_reasons": {"b": "deliberate"},
        "xfail_reasons": {},
        "exit_status": 0,
    }

    record = run_record_from_session(
        session,
        SessionIdentity(
            run_id="r1",
            layout="baseline",
            python_version="3.12",
            cache_state="warm",
            step_seconds=100.0,
            job_seconds=400.0,
            runner_label="runner-a",
            toolchain="toolchain-a",
        ),
    )

    assert record.node_ids == ("a", "a", "b"), (
        f"multiplicity must survive the adapter, got {record.node_ids}"
    )
    assert record.outcomes == (("a", "passed"), ("b", "skipped")), (
        f"outcomes must be carried, got {record.outcomes}"
    )
    assert record.skip_reasons == (("b", "deliberate"),), (
        f"skip reasons must be carried, got {record.skip_reasons}"
    )
    assert record.runner_label == "runner-a", (
        f"the runner fingerprint must be carried, got {record.runner_label!r}"
    )


def test_a_version_2_session_keeps_its_genuine_multiplicity() -> None:
    """Read a version 2 count as the multiplicity, not as the flat list.

    Under xdist the flat list is deliberately unique, so reading it as the
    multiset would erase a genuinely duplicated node. The counts field is what
    the comparison must trust.
    """
    record = run_record_from_session(_v2_session({"a": 2, "b": 1}), _identity())

    assert record.node_ids == ("a", "a", "b"), (
        f"a genuine duplicate must survive a version 2 document, got {record.node_ids}"
    )


def test_a_version_2_session_without_counts_is_refused() -> None:
    """Refuse a document whose multiplicity cannot be known.

    Treating a missing counts field as an empty one would drop the whole suite
    from the comparison, and treating it as one-per-node would erase a genuine
    duplicate. Either way the sample would be wrong without saying so.
    """
    session = _v2_session({"a": 1})
    del session["collected_counts"]

    with pytest.raises(EvidenceError) as raised:
        run_record_from_session(session, _identity())
    assert "collected_counts" in raised.value.reason, (
        f"the refusal must name the missing field, got {raised.value.reason}"
    )


def test_a_version_2_session_whose_counts_do_not_match_is_refused() -> None:
    """Refuse counts that name a node the session did not collect."""
    session = _v2_session({"a": 1})
    session["collected_counts"] = {"a": 1, "ghost": 1}

    with pytest.raises(EvidenceError) as raised:
        run_record_from_session(session, _identity())
    assert "collected_counts" in raised.value.reason, (
        f"the refusal must name the mismatched field, got {raised.value.reason}"
    )


def test_a_version_2_session_with_a_repeated_id_is_refused() -> None:
    """Refuse a flat list that repeats a node beside a count.

    A counts-bearing document states multiplicity in the counts, so a repeated
    entry in its flat list is malformed evidence rather than a genuine
    duplicate. Reading both would multiply the node by its count and inflate
    the fidelity comparison's multiset, which is exactly what the counts exist
    to prevent.
    """
    session = _v2_session({"a": 2})
    session["collected"] = ["a", "a"]

    with pytest.raises(EvidenceError) as raised:
        run_record_from_session(session, _identity())
    assert "collected_counts" in raised.value.reason, (
        f"the refusal must name the counts field, got {raised.value.reason}"
    )


def test_a_legacy_session_may_repeat_a_node() -> None:
    """Keep a repeated ID valid where the flat list is the only multiplicity.

    A version 1 document carries its multiplicity by repeating entries, so
    rejecting a repeat there would erase a genuine duplicate.
    """
    session = {
        "collected": ["a", "a", "b"],
        "outcomes": {},
        "skip_reasons": {},
        "xfail_reasons": {},
        "exit_status": 0,
    }

    record = run_record_from_session(session, _identity())
    assert record.node_ids == ("a", "a", "b"), (
        f"a legacy document keeps its repeated entry, got {record.node_ids}"
    )
