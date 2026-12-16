"""Tests for the fresh-process import-time benchmark's sampling.

The driver exists so an import-cost claim can be reproduced and re-derived
rather than trusted, so these tests exercise the boundary that owns the
promise: resolving a root, sampling it, and the comparison arithmetic. The
command line and the rendered documents live in ``test_import_time_cli.py``. No
test asserts a timing threshold: a wall-clock number is the driver's *product*,
not a property it can promise on a shared host.
"""

from __future__ import annotations

import collections
import pathlib as pth
import re
import sys
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from benchmarks import _import_time_sampling as sampling
from benchmarks import import_time_benchmark as bench
from tests.helpers.import_time import suite_root

# Several cases here sample through a real child, whose pipes the parent drains
# with `selectors`. That is a POSIX facility: the Windows default selector
# handles sockets, not pipes, so the benchmark refuses the platform rather than
# measuring nothing.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="The benchmark drains child pipes with POSIX selectors.",
)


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


def test_measure_once_keeps_a_root_containing_the_path_separator_whole(
    tmp_path: pth.Path,
) -> None:
    """A colon in a directory name must not split the root into two entries.

    ``PYTHONPATH`` is a path-separated list, so handing the root over in that
    variable would read ``beta:3`` as two directories and import something else,
    or nothing at all. The root travels as a child argument instead.
    """
    root = suite_root(tmp_path, "beta:3", '"""Package."""\n\nVALUE = 1\n')
    assert ":" in str(root), "the fixture must actually produce a separator"

    sample = bench.measure_once(root, "import cuprum")

    assert sample.modules == 1, (
        f"the root must be importable as one entry, got {sample.modules} modules"
    )


def test_invoke_child_rejects_a_non_finite_timeout(tmp_path: pth.Path) -> None:
    """An infinite timeout would leave the child unbounded.

    ``measure_once`` reaches ``invoke_child`` without building a
    ``SampleConfig``, so the launch boundary is what must refuse ``inf``.
    """
    root = suite_root(tmp_path, "tree", '"""Package."""\n')
    for bad in (float("inf"), 0.0, -1.0):
        with pytest.raises(ValueError, match="finite and positive"):
            bench.measure_once(root, "import cuprum", timeout_s=bad)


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


@st.composite
def _tree_layouts(draw: st.DrawFn) -> tuple[tuple[pth.Path, ...], tuple[str, ...]]:
    """Generate distinct root paths and a statement sequence for a comparison."""
    root_count = draw(st.integers(min_value=1, max_value=3))
    statement_count = draw(st.integers(min_value=1, max_value=3))
    roots = tuple(pth.Path(f"/scratch/tree{index}") for index in range(root_count))
    statements = tuple(f"import cuprum{index}" for index in range(statement_count))
    return roots, statements


@given(layout=_tree_layouts(), repeat=st.integers(min_value=1, max_value=3))
def test_compare_trees_reports_every_pair_exactly_once(
    layout: tuple[tuple[pth.Path, ...], tuple[str, ...]],
    repeat: int,
) -> None:
    """Every ``(root, statement)`` pair is measured exactly ``repeat`` times.

    The finite table cases pin interleaving on named shapes; this covers the
    range: any number of roots and statements, any repeat, and the two
    invariants that must hold for all of them — one measurement per pair, and
    ``repeat`` samples inside it. Root resolution is stubbed so the generated
    paths need not exist.
    """
    roots, statements = layout
    samples = {
        (root_index, statement_index): []
        for root_index in range(len(roots))
        for statement_index in range(len(statements))
    }
    calls: list[tuple[int, int]] = []

    def record(
        root: pth.Path, statement: str, _timeout: float, _pycache: object = None
    ) -> object:
        """Record which pair was sampled, then fake a sample."""
        root_index = roots.index(root)
        statement_index = statements.index(statement)
        calls.append((root_index, statement_index))
        # Encode the pair in the timing so a sample that ends up in the wrong
        # bucket is visible: identical fakes would let compare_trees exchange
        # two roots' samples without changing any count.
        marker = float(root_index * 10 + statement_index + 1)
        return bench.ImportSample(statement, marker, marker, 1)

    with (
        mock.patch.object(sampling, "_resolve_root", lambda root: root),
        mock.patch.object(sampling, "measure_once", record),
    ):
        measurements = bench.compare_trees(
            roots, statements, bench.SampleConfig(repeat=repeat)
        )

    assert len(measurements) == len(roots) * len(statements), (
        "there must be one measurement per root and statement, got "
        f"{len(measurements)} for {len(roots)}x{len(statements)}"
    )
    assert all(len(m.samples) == repeat for m in measurements), (
        f"each measurement must hold {repeat} samples"
    )
    misplaced = []
    for measurement in measurements:
        expected_marker = float(
            roots.index(pth.Path(measurement.root)) * 10
            + list(statements).index(measurement.statement)
            + 1
        )
        if any(s.import_ms != expected_marker for s in measurement.samples):
            misplaced.append((measurement.root, measurement.statement))
    assert not misplaced, (
        f"each measurement must hold only its own pair's samples; wrong: {misplaced}"
    )
    # Compare per-pair counts, not just the total: a comparison that samples one
    # pair too often and another too little has the right total and still passes
    # a set-membership check, so the distribution is what has to be asserted.
    expected_counts = dict.fromkeys(samples, repeat)
    assert dict(collections.Counter(calls)) == expected_counts, (
        "every pair must be sampled exactly "
        f"{repeat} times, got {dict(collections.Counter(calls))}"
    )
