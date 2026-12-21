"""Inherited descriptor separation and restoration for installed-wheel probes."""

from __future__ import annotations

import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed isolated probes.
import sys
import typing as typ

import pytest

from scripts.tests.supervised_fixture_support import ROOT

if typ.TYPE_CHECKING:
    from pathlib import Path

_PROBE = """
import os
import sys
from unittest import mock

sys.path.insert(0, str(__import__("pathlib").Path(sys.argv[1]) / "scripts"))
from supervised_contract_inherit import (
    run_with_inherited_output, require_inherited_output,
)


def count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except FileNotFoundError:
        print("SKIP_NO_PROCFS", flush=True)
        raise SystemExit(77)


class Boom(RuntimeError):
    pass


# The successful path: the run's output is captured and handed back.
def succeeding_run() -> str:
    print("coverage: 87.5%", flush=True)
    print("coverage-note", file=sys.stderr, flush=True)
    return "result"


returned, stdout, stderr = run_with_inherited_output(succeeding_run)
assert returned == "result", returned
assert stdout == "coverage: 87.5%\\n", stdout
assert stderr == "coverage-note\\n", stderr
require_inherited_output(stdout, stderr)

# The failing path: the failure propagates and descriptors are restored.
original = (os.fstat(1), os.fstat(2))
before = count()


def failing_run() -> None:
    print("never returned", flush=True)
    raise Boom("the supervised run failed")


try:
    run_with_inherited_output(failing_run)
except Boom:
    pass
else:
    raise SystemExit("the run's failure must propagate")

assert (os.fstat(1), os.fstat(2)) == original, "run failure changed descriptors"
after = count()
print(f"before={before} after={after}")
if after > before:
    raise SystemExit(f"the helper leaked {after - before} descriptor(s)")

# A failure during setup, after the first save but before the second: the
# helper must release both temporary files and the first saved descriptor.
calls = [0]
real_dup = os.dup


def failing_second_dup(fd: int) -> int:
    calls[0] += 1
    if calls[0] == 2:
        raise OSError("injected second os.dup failure")
    return real_dup(fd)


setup_before = count()
with mock.patch.object(os, "dup", side_effect=failing_second_dup):
    try:
        run_with_inherited_output(succeeding_run)
    except OSError:
        pass
    else:
        raise SystemExit("the injected setup failure must propagate")
assert (os.fstat(1), os.fstat(2)) == original, "setup failure changed descriptors"
setup_after = count()
print(f"setup_before={setup_before} setup_after={setup_after}")
if setup_after > setup_before:
    raise SystemExit(
        f"the partial setup leaked {setup_after - setup_before} descriptor(s)"
    )
"""


def test_the_helper_releases_every_descriptor_it_acquires(tmp_path: Path) -> None:
    """The captured text survives, and a raising run leaks no descriptor."""
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE, encoding="utf-8")

    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - a fixed argv with no shell.
        [sys.executable, "-I", str(probe), str(ROOT)],
        timeout=15.0,
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode == 77:
        pytest.skip("procfs is unavailable for descriptor counting")
    assert result.returncode == 0, (
        "the helper must capture the run's output, propagate its failure, and "
        "leak no descriptor; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "before=" in result.stdout, (
        f"the probe must report its descriptor counts; got {result.stdout!r}"
    )
    assert "setup_before=" in result.stdout, (
        f"the probe must report its partial-setup counts; got {result.stdout!r}"
    )


_CONTRACT_PROBE = """
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
import verify_supervised_bash_contract as probe
from cuprum import TimeoutExpired

root = Path(sys.argv[2])
mode = sys.argv[3]
env = probe._case_dir(root, mode)
marker = Path(env["WORKER_MARKER"])
report = Path(env["GC_COVERAGE_OUTPUT"])


class Command:
    def __call__(self, *_args):
        return self

    def run_sync(self, *, context, output):
        assert output.capture is False, "the timeout must exercise direct inheritance"
        pid = os.getpid() if mode == "live_worker" else 2147483647
        marker.write_text(str(pid), encoding="ascii")
        report.write_text(json.dumps({"percent": 87.5}), encoding="ascii")
        os.write(1, b"coverage: 87.5%\\n")
        os.write(1 if mode.endswith("misrouted") else 2, b"coverage-note\\n")
        if mode != "misrouted":
            raise TimeoutExpired(cmd=["fixture"], timeout=context.timeout)
        return SimpleNamespace(exit_code=0)


try:
    if mode == "misrouted":
        probe._check_inherited(Command(), env, marker, report)
    else:
        probe._check_timeout(Command(), env, marker)
except SystemExit as error:
    expected = (
        "must be dead" if mode == "live_worker" else "inherited stdout was misrouted"
    )
    assert expected in str(error), f"wrong contract failure: {error}"
    assert marker.exists() and report.exists(), "the probe must exercise the run"
    print(f"rejected {mode}: {error}", flush=True)
else:
    raise SystemExit(f"the probe accepted {mode}")
"""


@pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("setsid") is None,
    reason="the Bash wheel probe requires Linux setsid",
)
@pytest.mark.parametrize("mode", ["misrouted", "timeout_misrouted", "live_worker"])
def test_the_bash_probe_rejects_broken_inheritance_or_unfinished_cleanup(
    tmp_path: Path,
    mode: str,
) -> None:
    """The wheel probe rejects merged streams and a worker still alive at return."""
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed isolated probe.
        [sys.executable, "-I", "-c", _CONTRACT_PROBE, str(ROOT), str(tmp_path), mode],
        capture_output=True,
        text=True,
        check=False,
        timeout=15.0,
    )
    assert result.returncode == 0, (
        f"the probe must reject {mode}; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert f"rejected {mode}:" in result.stdout, (
        f"the negative control did not reach its rejection: {result.stdout!r}"
    )
