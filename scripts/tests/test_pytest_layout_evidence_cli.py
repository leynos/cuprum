"""Tests for the offline evidence command line.

The analysis modules expose functions; a reviewer needs commands. These tests
drive `fidelity` and `compare` as a caller would, against real files, and check
the two statuses that matter: success, and unusable evidence reported as its
own failure rather than as success with an empty report.
"""

from __future__ import annotations

import json
import typing as typ

import pytest

from scripts.pytest_layout_evidence_cli import main
from scripts.pytest_layout_session_adapter import SessionIdentity

if typ.TYPE_CHECKING:
    import pathlib as pth


def _write(tmp_path: pth.Path, name: str, nodes: tuple[str, ...]) -> pth.Path:
    """Write one artefact holding a single run."""
    path = tmp_path / name
    path.write_text(
        json.dumps({
            "runs": [
                {
                    "run_id": name,
                    "layout": "baseline" if "control" in name else "consolidated",
                    "python_version": "3.12",
                    "cache_state": "warm",
                    "node_ids": list(nodes),
                    "outcomes": dict.fromkeys(nodes, "passed"),
                }
            ]
        }),
        encoding="utf-8",
    )
    return path


def test_the_cli_writes_a_fidelity_report(tmp_path: pth.Path) -> None:
    """Prove the promised `fidelity` subcommand exists and persists a report."""
    control = _write(tmp_path, "control.json", ("a", "b"))
    candidate = _write(tmp_path, "candidate.json", ("a", "b"))
    output = tmp_path / "out"

    status = main([
        "fidelity",
        "--control",
        str(control),
        "--candidate",
        str(candidate),
        "--output",
        str(output),
    ])

    assert status == 0, f"the command must succeed, got {status}"
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["identical"] is True, f"identical inputs must compare equal: {report}"


def test_the_cli_refuses_an_unusable_artefact(tmp_path: pth.Path) -> None:
    """Report unusable evidence as a distinct status, not as success."""
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    status = main([
        "compare",
        "--input",
        str(broken),
        "--output",
        str(tmp_path / "out"),
    ])

    assert status == 1, f"unusable evidence must exit 1, got {status}"


def test_a_session_record_becomes_a_run_record() -> None:
    """Translate a produced session document into a run record.

    The plugin and the loader were written against different shapes. This is
    the adapter contract: a node collected twice survives as two entries, and
    the outcome, skip and xfail mappings reach the record.
    """
    from scripts.pytest_layout_session_adapter import (
        SessionIdentity,
        run_record_from_session,
    )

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


def _session_document(outcome: str) -> dict[str, object]:
    """Return one produced session document whose first node has ``outcome``."""
    return {
        "collected": ["a", "b"],
        "outcomes": {"a": outcome, "b": "passed"},
        "skip_reasons": {},
        "xfail_reasons": {},
        "exit_status": 0,
    }


def _run_artefact(tmp_path: pth.Path, name: str, layout: str, outcome: str) -> pth.Path:
    """Write one run-record artefact adapted from a produced session document."""
    from scripts.pytest_layout_session_adapter import (
        SessionIdentity,
        run_record_from_session,
    )

    record = run_record_from_session(
        _session_document(outcome),
        SessionIdentity(
            run_id=name,
            layout=layout,
            python_version="3.12",
            cache_state="warm",
            step_seconds=100.0,
            job_seconds=400.0,
            runner_label="runner-a",
            toolchain="toolchain-a",
        ),
    )
    path = tmp_path / f"{name}.json"
    path.write_text(
        json.dumps({
            "runs": [
                {
                    "run_id": record.run_id,
                    "layout": record.layout,
                    "python_version": record.python_version,
                    "cache_state": record.cache_state,
                    "step_seconds": record.step_seconds,
                    "job_seconds": record.job_seconds,
                    "node_ids": list(record.node_ids),
                    "exit_status": record.exit_status,
                    "failed": record.failed,
                    "outcomes": dict(record.outcomes),
                    "skip_reasons": dict(record.skip_reasons),
                    "xfail_reasons": dict(record.xfail_reasons),
                    "runner_label": record.runner_label,
                    "toolchain": record.toolchain,
                }
            ]
        }),
        encoding="utf-8",
    )
    return path


def test_a_produced_session_record_reaches_the_cli(tmp_path: pth.Path) -> None:
    """Carry a produced session document through the adapter into the CLI.

    The node names match on both sides, so only the differing outcomes can make
    the report non-identical, which is exactly the defect the review named.
    """
    control = _run_artefact(tmp_path, "control", "baseline", "passed")
    candidate = _run_artefact(tmp_path, "candidate", "consolidated", "failed")
    output = tmp_path / "out"

    status = main([
        "fidelity",
        "--control",
        str(control),
        "--candidate",
        str(candidate),
        "--output",
        str(output),
    ])

    assert status == 0, f"the command must succeed, got {status}"
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["identical"] is False, (
        f"matching node names with different outcomes must not be identical: {report}"
    )
    assert report["control_total"] == 2, (
        f"both nodes must survive the adapter, got {report['control_total']}"
    )


def test_the_cli_reads_a_plugin_session_document(tmp_path: pth.Path) -> None:
    """Point the CLI at the shape the plugin actually writes.

    No test code adapts the document here: the CLI detects a session artefact
    and translates it, which is the executable conversion path a reviewer
    would use on a downloaded CI artefact.
    """

    def write(name: str, outcome: str) -> pth.Path:
        path = tmp_path / f"{name}.json"
        path.write_text(
            json.dumps({
                "invocation_id": name,
                "collected": ["a", "b"],
                "outcomes": {"a": outcome, "b": "passed"},
                "skip_reasons": {},
                "xfail_reasons": {},
                "exit_status": 0,
            }),
            encoding="utf-8",
        )
        return path

    output = tmp_path / "out"
    status = main([
        "fidelity",
        "--control",
        str(write("control", "passed")),
        "--candidate",
        str(write("candidate", "failed")),
        "--output",
        str(output),
    ])

    assert status == 0, f"the command must accept a session artefact, got {status}"
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["identical"] is False, (
        "outcomes must still decide identity when the input is a session "
        f"artefact: {report}"
    )


def test_the_cli_combines_a_directory_of_session_documents(
    tmp_path: pth.Path,
) -> None:
    """Aggregate every session document in a lane directory.

    A run starts many pytest sessions, so a complete lane is a directory. The
    report's totals must reflect all documents, not one.
    """
    lane = tmp_path / "control"
    lane.mkdir()
    for index, node in enumerate(("a", "b")):
        (lane / f"s{index}.json").write_text(
            json.dumps({
                "invocation_id": f"s{index}",
                "collected": [node],
                "outcomes": {node: "passed"},
                "skip_reasons": {},
                "xfail_reasons": {},
                "exit_status": 0,
            }),
            encoding="utf-8",
        )

    output = tmp_path / "out"
    status = main([
        "fidelity",
        "--control",
        str(lane),
        "--candidate",
        str(lane),
        "--output",
        str(output),
    ])

    assert status == 0, f"a directory lane must be accepted, got {status}"
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["control_total"] == 2, (
        f"both session documents must be counted, got {report['control_total']}"
    )


def test_the_cli_reports_a_missing_fidelity_input_as_evidence(
    tmp_path: pth.Path,
) -> None:
    """Route a missing input through the evidence status, not a traceback."""
    status = main([
        "fidelity",
        "--control",
        str(tmp_path / "absent.json"),
        "--candidate",
        str(tmp_path / "absent.json"),
        "--output",
        str(tmp_path / "out"),
    ])

    assert status == 1, f"a missing input must exit 1, got {status}"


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


def _identity() -> SessionIdentity:
    """Return the workflow facts a produced session needs, minus timings."""
    return SessionIdentity(
        run_id="r1", layout="baseline", python_version="3.12", cache_state="warm"
    )


def test_a_version_2_session_keeps_its_genuine_multiplicity() -> None:
    """Read a version 2 count as the multiplicity, not as the flat list.

    Under xdist the flat list is deliberately unique, so reading it as the
    multiset would erase a genuinely duplicated node. The counts field is what
    the comparison must trust.
    """
    from scripts.pytest_layout_session_adapter import run_record_from_session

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
    from scripts.pytest_layout_loader import EvidenceError
    from scripts.pytest_layout_session_adapter import run_record_from_session

    session = _v2_session({"a": 1})
    del session["collected_counts"]

    with pytest.raises(EvidenceError) as raised:
        run_record_from_session(session, _identity())
    assert "collected_counts" in raised.value.reason, (
        f"the refusal must name the missing field, got {raised.value.reason}"
    )


def test_a_version_2_session_whose_counts_do_not_match_is_refused() -> None:
    """Refuse counts that name a node the session did not collect."""
    from scripts.pytest_layout_loader import EvidenceError
    from scripts.pytest_layout_session_adapter import run_record_from_session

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
    from scripts.pytest_layout_loader import EvidenceError
    from scripts.pytest_layout_session_adapter import run_record_from_session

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
    from scripts.pytest_layout_session_adapter import run_record_from_session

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
