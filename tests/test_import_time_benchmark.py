"""Tests for the fresh-process import-time benchmark driver.

The driver exists so an import-cost claim can be reproduced and re-derived
rather than trusted, so these tests exercise the boundary that owns the
promise: the command-line entry point, the child-process invocation, and the
summary arithmetic. No test asserts a timing threshold: a wall-clock number is
the driver's *product*, not a property it can promise on a shared host.
"""

from __future__ import annotations

import json
import pathlib as pth
import re
import sys
import typing as typ
from unittest import mock

import pytest

from benchmarks import _import_time_reporting as reporting
from benchmarks import _import_time_sampling as sampling
from benchmarks import import_time_benchmark as bench
from tests.helpers.import_time import suite_root


def test_measure_once_reports_the_children_own_numbers(tmp_path: pth.Path) -> None:
    """A sample carries the statement time, module count, and process time."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n\nVALUE = 1\n')

    sample = bench.measure_once(root, "import cuprum")

    assert sample.statement == "import cuprum", "the statement must be recorded"
    assert sample.modules == 1, "a bare package import loads exactly the package"
    assert sample.import_ms > 0.0, "the statement takes measurable time"
    assert sample.total_ms >= sample.import_ms, (
        "the whole process cannot be faster than the import inside it, got "
        f"total={sample.total_ms} import={sample.import_ms}"
    )


def test_measure_once_counts_submodules_loaded_by_the_statement(
    tmp_path: pth.Path,
) -> None:
    """The module count reflects what the statement actually reached."""
    root = suite_root(
        tmp_path,
        "tree",
        '"""Package."""\n\nfrom cuprum import helper\n',
    )
    (root / "cuprum" / "helper.py").write_text('"""Helper."""\n', encoding="utf-8")

    sample = bench.measure_once(root, "import cuprum")

    assert sample.modules == 2, f"expected package plus helper, got {sample.modules}"


def test_measure_once_reports_an_import_failure_with_its_traceback(
    tmp_path: pth.Path,
) -> None:
    """A broken tree fails loudly instead of yielding a bogus sample."""
    root = suite_root(
        tmp_path, "tree", '"""Package."""\n\nraise RuntimeError("boom")\n'
    )

    with pytest.raises(ImportError, match="boom"):
        bench.measure_once(root, "import cuprum")


def test_measurement_rejects_an_unstable_module_count(tmp_path: pth.Path) -> None:
    """A tree whose module count varies between runs cannot be compared."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')
    first = bench.ImportSample("import cuprum", 1.0, 2.0, 1)
    second = bench.ImportSample("import cuprum", 1.0, 2.0, 2)
    measurement = bench.ImportMeasurement(
        label="tree",
        root=str(root),
        statement="import cuprum",
        samples=(first, second),
    )

    with pytest.raises(ValueError, match="unstable module count"):
        _ = measurement.modules


def test_measurement_summary_uses_min_and_median(tmp_path: pth.Path) -> None:
    """The summary statistics are the sample minimum and median."""
    samples = (
        bench.ImportSample("import cuprum", 10.0, 20.0, 5),
        bench.ImportSample("import cuprum", 30.0, 40.0, 5),
        bench.ImportSample("import cuprum", 20.0, 30.0, 5),
    )
    measurement = bench.ImportMeasurement(
        label="tree",
        root=str(tmp_path),
        statement="import cuprum",
        samples=samples,
    )

    assert measurement.min_import_ms == pytest.approx(10.0), (
        "the minimum must be the fastest statement time"
    )
    assert measurement.median_import_ms == pytest.approx(20.0), (
        "the median must be the middle statement time"
    )
    assert measurement.min_total_ms == pytest.approx(20.0), (
        "the minimum must be the fastest whole-process time"
    )
    assert measurement.median_total_ms == pytest.approx(30.0), (
        "the median must be the middle whole-process time"
    )


def test_benchmark_tree_samples_every_statement(tmp_path: pth.Path) -> None:
    """One measurement is produced per statement, in the order requested."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')
    statements = ("import cuprum", "import cuprum")

    measurements = bench.benchmark_tree(root, statements, bench.SampleConfig(repeat=2))

    assert [m.statement for m in measurements] == list(statements), (
        "the statement order must be preserved"
    )
    assert all(len(m.samples) == 2 for m in measurements), (
        "each statement must be sampled the requested number of times"
    )


def test_benchmark_tree_rejects_a_non_positive_repeat(tmp_path: pth.Path) -> None:
    """A zero repeat is a caller error, not an empty measurement."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')

    with pytest.raises(ValueError, match="repeat must be at least 1"):
        bench.benchmark_tree(root, ("import cuprum",), bench.SampleConfig(repeat=0))


def test_benchmark_tree_accepts_a_relative_root(
    tmp_path: pth.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative root is resolved before the child, which runs from ``/``."""
    suite_root(tmp_path, "tree", '"""Package."""\n')
    monkeypatch.chdir(tmp_path)

    measurements = bench.benchmark_tree(
        pth.Path("tree"), ("import cuprum",), bench.SampleConfig(repeat=1)
    )

    (measurement,) = measurements
    assert measurement.root == str((tmp_path / "tree").resolve()), (
        f"the child's PYTHONPATH must name an absolute path, got {measurement.root!r}"
    )
    assert measurement.samples[0].modules == 1, (
        "a relative root must still be importable by the child, got "
        f"{measurement.samples[0].modules} modules"
    )


def test_compare_trees_interleaves_the_roots(tmp_path: pth.Path) -> None:
    """Comparison sampling alternates the roots within each round.

    The interleaving is what makes the comparison fair on a loaded host. A
    root-major loop (baseline twice, then candidate twice) would pass a check
    on the returned labels alone, so the request order itself is what is pinned.
    """
    baseline = suite_root(tmp_path / "a", "baseline", '"""Package."""\n')
    candidate = suite_root(tmp_path / "b", "candidate", '"""Package."""\n')
    requested: list[str] = []

    def record(
        root: pth.Path, statement: str, _timeout: float, _pycache: object = None
    ) -> object:
        """Record the root a sample was requested for, then fake a sample."""
        requested.append(root.name)
        return bench.ImportSample(statement, 1.0, 2.0, 1)

    with mock.patch.object(sampling, "measure_once", record):
        measurements = bench.compare_trees(
            (baseline, candidate), ("import cuprum",), bench.SampleConfig(repeat=2)
        )

    assert requested == ["baseline", "candidate", "baseline", "candidate"], (
        f"each round must visit both roots before the next round, got {requested}"
    )
    assert all(len(m.samples) == 2 for m in measurements), (
        "interleaving must not change the per-root sample count"
    )


def test_compare_trees_keeps_duplicate_statements_separate(
    tmp_path: pth.Path,
) -> None:
    """Two identical ``--statement`` values stay two measurements."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')

    measurements = bench.compare_trees(
        (root,), ("import cuprum", "import cuprum"), bench.SampleConfig(repeat=1)
    )

    assert len(measurements) == 2, (
        f"each occurrence must be reported, got {len(measurements)}"
    )
    assert all(len(m.samples) == 1 for m in measurements), (
        "duplicate statements must not share one sample sequence"
    )


def test_resolve_roots_rejects_a_directory_without_the_package(
    tmp_path: pth.Path,
) -> None:
    """A root that holds no ``cuprum`` package is refused with its path."""
    with pytest.raises(ValueError, match=re.escape(str(tmp_path))):
        bench._resolve_roots([str(tmp_path)], root=None)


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
    for statement in bench.DEFAULT_STATEMENTS:
        rendered = statement if len(statement) <= 46 else statement[:43] + "..."
        assert rendered in table, f"the table must include {statement!r}"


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


def test_compare_trees_disambiguates_same_named_roots(tmp_path: pth.Path) -> None:
    """Two roots whose directories share a name still get distinct labels."""
    first = suite_root(tmp_path / "a", "src", '"""Package."""\n')
    second = suite_root(tmp_path / "b", "src", '"""Package."""\n')

    measurements = bench.compare_trees(
        (first, second), ("import cuprum",), bench.SampleConfig(repeat=1)
    )

    labels = [m.label for m in measurements]
    assert len(set(labels)) == 2, (
        f"colliding root names must be qualified, got labels {labels}"
    )
    assert all(label.endswith("src") for label in labels), (
        f"each qualified label must still name the root, got {labels}"
    )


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


def test_sample_config_rejects_a_non_finite_or_non_positive_timeout() -> None:
    """An infinite or non-positive timeout would leave a child unbounded."""
    for bad in (float("inf"), 0.0, -1.0):
        with pytest.raises(ValueError, match="finite and positive"):
            bench.SampleConfig(timeout_s=bad)


def test_sample_config_accepts_a_finite_positive_timeout() -> None:
    """An ordinary finite timeout stays valid."""
    config = bench.SampleConfig(timeout_s=5.0)

    assert config.timeout_s == pytest.approx(5.0), (
        "a finite positive timeout must be preserved"
    )


def test_measure_once_resolves_a_relative_pycache_prefix(
    tmp_path: pth.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative prefix reaches the child as an absolute path."""
    root = suite_root(tmp_path, "tree", '"""Package."""\n')
    monkeypatch.chdir(tmp_path)
    seen: list[object] = []

    def record(_root: pth.Path, _stmt: str, _to: float, pycache: object) -> object:
        """Capture the resolved prefix and fake a raw measurement tuple."""
        seen.append(pycache)
        return (1.0, 1, 2.0)

    with mock.patch.object(sampling, "invoke_child", record):
        sampling.measure_once(root, "import cuprum", pycache_prefix=pth.Path("cache"))

    assert seen, "the child must have been invoked once"
    assert pth.Path(str(seen[0])).is_absolute(), (
        f"a relative prefix must be resolved before the child, got {seen!r}"
    )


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
