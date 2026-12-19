"""The inherited-output helper releases every descriptor it acquires.

``run_with_inherited_output`` saves both standard descriptors, redirects them
into one pipe, and reads the pipe back. The setup is several separate
acquisitions, and the interesting failure is a partial one: a run that raises
must not leak the read end, and a save that fails must not leak the pipe it was
about to redirect.

The case counts the process's own descriptors across a raising run rather than
asserting that some close was attempted, because a leaked descriptor is only
visible in the count. It runs in a subprocess so the count is not polluted by
anything else the test session has open.
"""

from __future__ import annotations

import subprocess  # ruff: ignore[suspicious-subprocess-import] - the case must own a clean descriptor table.
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

_PROBE = """
import os
import sys

sys.path.insert(0, str(__import__("pathlib").Path(sys.argv[1]) / "scripts"))
from supervised_contract_inherit import run_with_inherited_output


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
    print("captured-text", flush=True)
    return "result"


returned, data = run_with_inherited_output(succeeding_run)
assert returned == "result", returned
assert data == "captured-text\\n", data

# The failing path: the failure propagates and nothing is left open.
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

after = count()
print(f"before={before} after={after}")
if after > before:
    raise SystemExit(f"the helper leaked {after - before} descriptor(s)")

# A failure during setup, after the first save but before the second: the
# helper must release both the pipe and the first saved descriptor.
calls = [0]
real_dup = os.dup


def failing_second_dup(fd: int) -> int:
    calls[0] += 1
    if calls[0] == 2:
        raise OSError("injected second os.dup failure")
    return real_dup(fd)


setup_before = count()
os.dup = failing_second_dup
try:
    try:
        run_with_inherited_output(succeeding_run)
    except OSError:
        pass
    else:
        raise SystemExit("the injected setup failure must propagate")
finally:
    os.dup = real_dup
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
