"""Tests for the import-time benchmark's command line and rendered documents.

The driver's product is a document a human reads, either as the summary table
or as JSON, so these cases pin the boundary that owns it: argument handling, the
file/stdout contract, and the rendering of a measurement whose module count
could not be stabilized. Sampling itself is covered beside the driver in
``test_import_time_benchmark.py``.
"""

from __future__ import annotations

import json
import sys
import typing as typ

import pytest

from benchmarks import _import_time_reporting as reporting
from benchmarks import import_time_benchmark as bench
from tests.helpers.import_time import suite_root

if typ.TYPE_CHECKING:
    import pathlib as pth

# A CLI run samples through a real child, whose pipes the parent drains with
# `selectors`. That is a POSIX facility: the Windows default selector handles
# sockets, not pipes, so the benchmark refuses the platform rather than
# measuring nothing.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="The benchmark drains child pipes with POSIX selectors.",
)


def test_main_writes_the_document_and_prints_it(
    tmp_path: pth.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI writes the JSON document it prints, samples included."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')
    output = tmp_path / "out" / "import-time.json"

    exit_code = bench.main([
        "--root",
        str(root),
        "--statement",
        "import cuprum",
        "--repeat",
        "1",
        "--output",
        str(output),
        "--json",
    ])

    assert exit_code == 0, "a successful run must exit zero"
    written = json.loads(output.read_text(encoding="utf-8"))
    printed = json.loads(capsys.readouterr().out)
    assert written == printed, "the file and stdout must carry the same document"
    (measurement,) = written["measurements"]
    assert measurement["modules"] == 1, "the document must record the module count"
    assert written["interpreter"] == sys.version, (
        "the document must name the interpreter it measured"
    )
    assert len(measurement["samples"]) == 1, "every sample must be retained"


def test_main_defaults_to_the_standard_statements(
    tmp_path: pth.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Omitting ``--statement`` measures the documented default set."""
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nimport cuprum.sh\n\nProgram = cuprum.sh.Program\n'
        "ProgramCatalogue = cuprum.sh.ProgramCatalogue\nsh = cuprum.sh\n",
    )
    (root / "cuprum" / "sh.py").write_text(
        '"""Shim."""\n\nProgram = object\nProgramCatalogue = object\n'
    )

    bench.main(["--root", str(root), "--repeat", "1"])

    table = capsys.readouterr().out
    assert "modules" in table, "the default rendering is the summary table"
    # Literal expectations, not a loop over DEFAULT_STATEMENTS: a loop fed from
    # the same constant the code renders from passes whatever that constant
    # becomes, so it cannot catch a default that was dropped, reordered or
    # renamed. These four rows are the documented set, in order.
    for expected in (
        "import cuprum",
        "from cuprum import Program",
        "from cuprum import Program, ProgramCatalogu...",
        "import cuprum.sh",
    ):
        assert expected in table, f"the default table must include {expected!r}"
    # Order matters: the cheapest statement is reported first, and a reordering
    # would change which row a reader compares against which.
    positions = [
        table.index(expected)
        for expected in (
            "import cuprum",
            "from cuprum import Program",
            "from cuprum import Program, ProgramCatalogu...",
            "import cuprum.sh",
        )
    ]
    assert positions == sorted(positions), (
        f"the documented statements must appear in order, got {positions}"
    )
    assert table.count("cuprum") >= 4, "every default row must reach its own line"


def test_main_reports_bad_arguments_as_usage_errors(tmp_path: pth.Path) -> None:
    """Invalid repeat, timeout, or root exit 2 instead of raising a traceback."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')
    for argv in (
        ["--root", str(root), "--repeat", "0"],
        ["--root", str(root), "--timeout", "inf"],
        ["--root", str(tmp_path / "missing")],
    ):
        with pytest.raises(SystemExit) as excinfo:
            bench.main(argv)
        assert excinfo.value.code == 2, (
            f"a usage error must exit 2, got {excinfo.value.code} for {argv}"
        )


def test_summarize_truncates_a_long_statement(tmp_path: pth.Path) -> None:
    """A statement wider than the column is ellipsised, not wrapped."""
    sample = bench.ImportSample("x" * 60, 1.0, 2.0, 1)
    measurement = bench.ImportMeasurement(
        label="tree",
        root=str(tmp_path),
        statement="x" * 60,
        samples=(sample,),
    )

    table = bench.summarize([measurement])

    assert "x" * 60 not in table, "the full statement must not be emitted"
    assert "x" * 43 + "..." in table, "the truncation must be visible"


def test_typed_json_document_is_serializable(tmp_path: pth.Path) -> None:
    """The JSON renderer emits only standard types."""
    sample = bench.ImportSample("import cuprum", 1.5, 2.5, 3)
    measurement = bench.ImportMeasurement(
        label="tree",
        root=str(tmp_path),
        statement="import cuprum",
        samples=(sample,),
    )

    rendered = reporting.measurement_to_json(measurement)

    assert typ.cast("dict[str, object]", rendered)["samples"] == [
        {"import_ms": 1.5, "total_ms": 2.5, "modules": 3}
    ], "nested samples must be plain mappings"


def test_measurement_json_reports_an_unstable_count_without_losing_samples(
    tmp_path: pth.Path,
) -> None:
    """An unstable module count is reported, not raised, when serializing."""
    sample_a = bench.ImportSample("import cuprum", 1.0, 2.0, 41)
    sample_b = bench.ImportSample("import cuprum", 1.0, 2.0, 42)
    measurement = bench.ImportMeasurement(
        label="tree",
        root=str(tmp_path),
        statement="import cuprum",
        samples=(sample_a, sample_b),
    )

    rendered = reporting.measurement_to_json(measurement)

    assert rendered["modules"] is None, "an unstable count must serialize as null"
    assert "modules_error" in rendered, "the reason must be carried alongside"
    assert len(rendered["samples"]) == 2, "the raw samples must be preserved"
