"""Real-child, externally supervised tests for owned live byte streams.

Each scenario runs in a separate interpreter under
:func:`tests.helpers.supervised_scenario.run_scenario`, which owns the
scenario's session and kills it on a hard deadline. A rescued timeout is
reported as a failure, so a hang can never be mistaken for a pass.
"""

from __future__ import annotations

import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - starts a real session leader for the reclaim test.
import sys
from pathlib import (
    Path,  # ruff: ignore[typing-only-standard-library-import] - pytest resolves fixture annotations at runtime
)

import pytest

from cuprum.unittests._live_byte_stream_support import (
    _PORTABLE_SCENARIOS,
    _POSIX_SCENARIOS,
    _assert_ok,
)
from tests.helpers.supervised_scenario import (
    _reclaim_owned_group,
    run_scenario,
)


@pytest.mark.timeout(25)
@pytest.mark.parametrize("name", _PORTABLE_SCENARIOS)
def test_real_child_scenario_succeeds(name: str) -> None:
    """Every portable live-byte scenario completes within the watchdog."""
    _assert_ok(run_scenario(name))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups are required")
@pytest.mark.timeout(25)
@pytest.mark.parametrize("wait_route", ["wait4", "fallback"])
@pytest.mark.parametrize("name", _POSIX_SCENARIOS)
def test_posix_scenario_succeeds(name: str, wait_route: str) -> None:
    """The POSIX-only scenarios settle on both reaping routes."""
    _assert_ok(
        run_scenario(
            name,
            env={"CUPRUM_LIVE_SCENARIO_WAIT_ROUTE": wait_route},
        )
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups are required")
@pytest.mark.timeout(15)
def test_supervisor_reclaims_a_recorded_owned_group(tmp_path: Path) -> None:
    """A rescued timeout kills the group the scenario recorded."""
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    ) as process:
        (tmp_path / "owned-group.pid").write_text(str(process.pid), encoding="utf-8")
        try:
            _reclaim_owned_group(tmp_path)
            process.wait(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        assert process.returncode == -signal.SIGKILL, (
            f"the recorded group must be killed, got {process.returncode}"
        )
