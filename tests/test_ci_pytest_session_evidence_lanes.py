"""Lane-fidelity tests for the opt-in pytest session-evidence plugin.

The plugin's basic behaviour is covered in
`tests/test_ci_pytest_session_evidence.py`: inert when unset, one record when
asked, status preserved. These tests cover the two ways a record can describe
the wrong lane even though nothing visibly fails:

- under `pytest-xdist` every worker collects the whole suite under
  `--dist loadfile`, so a record that concatenates each worker's collection
  reports a duplicate that the run never made;
- a pytest process started inside a running test inherits the evidence
  directory and writes its own suite into the parent lane.

Both are failures of *fidelity*: two lanes that ran the same tests would
appear to differ, or a lane would be credited with another suite's nodes. The
offline fidelity comparison reads these records, so a wrong record is worse
than no record.
"""

from __future__ import annotations

import json
import os
import pathlib as pth
import subprocess  # ruff: ignore[suspicious-subprocess-import] - drive real pytest sessions.
import sys
import typing as typ

import pytest

from tests.helpers.pytest_session_storage import EVIDENCE_ENV

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: These tests start real pytest sessions, each a fresh interpreter that
#: imports pytest and this plugin. The global 30-second budget is meant for one
#: test body and is far too tight for that under load, so give each test room
#: for several child sessions plus the outer run's own `_run` timeout.
_LANE_TIMEOUT_SECONDS = 300

_XDIST_MODULE_A = '''"""Two passing tests, in the first xdist module."""


def test_alpha() -> None:
    """Pass so the module contributes a collected node."""


def test_beta() -> None:
    """Pass so the module contributes a second collected node."""
'''

_XDIST_MODULE_B = '''"""One passing test, in the second xdist module."""


def test_gamma() -> None:
    """Pass so the module contributes a node the first module lacks."""
'''

_NESTED = '''"""A test that spawns a nested pytest, as the real suite does."""

import os
import subprocess
import sys


def test_spawns_a_nested_pytest(tmp_path) -> None:
    """Run pytest inside a test, the way a Make-recipe contract does."""
    child = tmp_path / "test_child.py"
    child.write_text("def test_child() -> None:\\n    pass\\n", encoding="utf-8")
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\\n", encoding="utf-8")
    environment = dict(os.environ)
    # The outer suite may run under warning filters a plain child would trip
    # over, and a configuration file above the child (a stray
    # `/tmp/pyproject.toml` is a known local hazard) would add its own
    # `addopts`. This test is about evidence routing, not either of those.
    environment.pop("PYTHONWARNINGS", None)
    # The repository's root `conftest.py` lists the evidence plugin in
    # `pytest_plugins`, so a child pytest started inside the tree loads it.
    # Name it explicitly so this generated suite reproduces that path.
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-W",
            "ignore",
            "-p",
            "tests.helpers.pytest_session_evidence",
            "-c",
            str(config),
            f"--rootdir={tmp_path}",
            str(child),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
        # Bound the child well inside the outer `_run` budget, so a hung nested
        # run fails here rather than being orphaned when the outer timeout
        # kills only its immediate pytest parent.
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
'''


def _write(directory: pth.Path, name: str, body: str) -> pth.Path:
    """Write one generated test module into ``directory``."""
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


def _run(
    target: pth.Path,
    evidence_dir: pth.Path | None,
    *extra: str,
) -> subprocess.CompletedProcess[str]:
    """Run real pytest over ``target``, a module or a directory.

    Parameters
    ----------
    target : pathlib.Path
        The module or directory to collect.
    evidence_dir : pathlib.Path or None
        Evidence directory to request, or ``None`` to leave the plugin off.
    *extra : str
        Further pytest arguments, such as ``-n 2``.

    Returns
    -------
    subprocess.CompletedProcess of str
        The finished process, with captured output.
    """
    environment = {
        key: value for key, value in os.environ.items() if key != EVIDENCE_ENV
    }
    if evidence_dir is not None:
        environment[EVIDENCE_ENV] = str(evidence_dir)
    # A deliberate second invocation must look top-level; `PYTEST_CURRENT_TEST`
    # is set in this process while a test runs and would otherwise be inherited,
    # making the child look nested and suppressing its evidence.
    environment.pop("PYTEST_CURRENT_TEST", None)
    root = pth.Path(__file__).resolve().parents[1]
    environment["PYTHONPATH"] = str(root)
    # The generated suite lives under the system temporary directory, where a
    # stray configuration file could contribute its own `addopts` and plugins.
    # Pin the config and the root so only this plugin runs.
    parent = target if target.is_dir() else target.parent
    config = parent / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    arguments = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "tests.helpers.pytest_session_evidence",
        "-c",
        str(config),
        f"--rootdir={parent}",
        *extra,
        str(target),
    ]
    # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv; no shell
    return subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        check=False,
        env=environment,
        timeout=180,
    )


def _only_record(evidence_dir: pth.Path) -> dict[str, object]:
    """Return the single record written into ``evidence_dir``."""
    records = sorted(evidence_dir.glob("pytest-evidence-*.json"))
    assert len(records) == 1, f"expected exactly one record, got {records}"
    return typ.cast(
        "dict[str, object]",
        json.loads(records[0].read_text(encoding="utf-8")),
    )


def _nodes(record: dict[str, object], field: str = "collected") -> list[str]:
    """Return one list-valued field of a record as a list of strings."""
    return typ.cast("list[str]", record[field])


def _serial_nodes(suite_directory: pth.Path) -> set[str]:
    """Return the node set a serial run of ``suite_directory`` collects.

    Returns
    -------
    set of str
        The collected node IDs from one serial run with evidence on.
    """
    evidence_dir = suite_directory / "serial-evidence"
    completed = _run(suite_directory, evidence_dir)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return set(_nodes(_only_record(evidence_dir)))


@pytest.mark.timeout(_LANE_TIMEOUT_SECONDS)
@pytest.mark.parametrize("dist", ["load", "loadscope", "loadfile"])
def test_xdist_writes_one_record_without_duplicating_nodes(
    tmp_path: pth.Path, dist: str
) -> None:
    """Record each node once when the run fans out across workers.

    Each worker collects the whole suite whichever distribution strategy is
    used, and the controller hears about each worker's collection.
    Concatenating one list per report records every node once per worker: the
    fidelity comparison would then see a duplicate collection the run never
    made. The record must describe the suite, not the fan-out, and only the
    controller may write it. All three strategies are exercised because the
    plugin's claim is that they all report identical collections, not just the
    shipped `loadfile` default.
    """
    suite_directory = tmp_path / "suite"
    suite_directory.mkdir()
    _write(suite_directory, "test_alpha.py", _XDIST_MODULE_A)
    _write(suite_directory, "test_gamma.py", _XDIST_MODULE_B)
    serial = _serial_nodes(suite_directory)
    modules = {node.split("::", 1)[0] for node in serial}
    assert {"test_alpha.py", "test_gamma.py"} <= modules, (
        f"the serial run must collect both modules, got {sorted(modules)}"
    )

    evidence_dir = tmp_path / "xdist-evidence"
    completed = _run(suite_directory, evidence_dir, "-n", "2", "--dist", dist)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    record = _only_record(evidence_dir)
    collected = _nodes(record)

    assert len(collected) == len(set(collected)), (
        f"--dist {dist}: the xdist record must not duplicate a node per worker; "
        f"got {len(collected)} entries for {len(set(collected))} distinct nodes"
    )
    assert set(collected) == serial, (
        f"--dist {dist}: the xdist record must collect the same nodes as the "
        f"serial run; serial-only={sorted(serial - set(collected))}, "
        f"xdist-only={sorted(set(collected) - serial)}"
    )
    outcomes = set(typ.cast("cabc.Mapping[str, str]", record["outcomes"]))
    assert outcomes == serial, (
        f"--dist {dist}: every collected node must carry an outcome under "
        f"xdist; missing={sorted(serial - outcomes)}"
    )


@pytest.mark.timeout(_LANE_TIMEOUT_SECONDS)
def test_a_nested_pytest_does_not_write_into_the_parent_lane(
    tmp_path: pth.Path,
) -> None:
    """Keep an outer lane's evidence to the outer run's own suite.

    A test that runs `make`, whose recipe runs pytest, inherits
    `CUPRUM_PYTEST_EVIDENCE_DIR`. Without a guard the child writes its own
    suite's nodes into the parent lane, and the fidelity comparison sees two
    unrelated suites mixed together.
    """
    suite = _write(tmp_path, "test_nested.py", _NESTED)
    evidence_dir = tmp_path / "evidence"
    completed = _run(suite, evidence_dir)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    record = _only_record(evidence_dir)
    assert _nodes(record) == ["test_nested.py::test_spawns_a_nested_pytest"], (
        f"the parent lane must hold only the parent run's node, got {_nodes(record)}"
    )


@pytest.mark.timeout(_LANE_TIMEOUT_SECONDS)
def test_a_kept_duplicate_is_recorded_twice(tmp_path: pth.Path) -> None:
    """Preserve multiplicity so a real duplicate selection stays visible.

    ``--keep-duplicates`` makes pytest collect one node twice. A record that
    stored node names in a set would collapse that to one entry, and the
    fidelity comparison would lose the duplicate it exists to detect. A
    deliberate duplicate in one process, and the same selection under xdist,
    must both keep the node twice.
    """
    suite = _write(
        tmp_path,
        "test_duplicate.py",
        '"""One passing test, collected twice on request."""\n\n\n'
        "def test_only() -> None:\n"
        '    """Pass once per collection."""\n',
    )

    serial_evidence = tmp_path / "serial-evidence"
    serial = _run(suite, serial_evidence, "--keep-duplicates", str(suite))
    assert serial.returncode == 0, serial.stdout + serial.stderr
    serial_nodes = _nodes(_only_record(serial_evidence))
    assert serial_nodes.count("test_duplicate.py::test_only") == 2, (
        f"a kept duplicate must be recorded twice, got {serial_nodes}"
    )

    xdist_evidence = tmp_path / "xdist-evidence"
    xdist = _run(suite, xdist_evidence, "--keep-duplicates", "-n", "2", str(suite))
    assert xdist.returncode == 0, xdist.stdout + xdist.stderr
    xdist_nodes = _nodes(_only_record(xdist_evidence))
    assert xdist_nodes.count("test_duplicate.py::test_only") == 2, (
        "xdist must take one worker's collection with its multiplicity, got "
        f"{xdist_nodes}"
    )
