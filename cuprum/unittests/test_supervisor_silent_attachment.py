"""An independent watchdog bounds silent supervisor attachment cleanup."""

from __future__ import annotations

import pytest

from cuprum.unittests._supervised_descendants_support import _linux_only
from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

pytestmark = _linux_only

# The real supervisor still starts and reaps its command. Suppressing wire
# announcements and retaining the control peer prevent both a final record and
# EOF, reproducing the attachment reader's silent-peer boundary.
_SUPERVISOR = """
import sys, types
package = types.ModuleType("cuprum")
package.__path__ = [sys.argv.pop(1)]
sys.modules["cuprum"] = package
from cuprum import _supervisor_runtime as runtime
from cuprum import _supervisor_supervision as supervision
def silent(*args):
    pass
runtime._send = silent
supervision._send = silent
raise SystemExit(runtime.main())
"""
_DRIVER = """
import asyncio, io, logging, os, sys, tempfile
from pathlib import Path
import pytest
from cuprum import sh
from cuprum import _supervisor_spawn
from cuprum.events import GroupTeardownOutcome
from cuprum.unittests.test_supervisor_partial_attachment import _PartialAttachmentProbe

retained_control = []
original = _supervisor_spawn._control_socket
def control(descriptor):
    parent, child = original(descriptor)
    retained_control.append(os.dup(child.fileno()))
    return parent, child

messages = io.StringIO()
handler = logging.StreamHandler(messages)
logging.getLogger().addHandler(handler)
with tempfile.TemporaryDirectory(prefix="cuprum-silent-attachment-") as directory:
    shim = Path(directory) / "supervisor.py"
    shim.write_text(sys.argv[2], encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        probe = _PartialAttachmentProbe(patch, shim, sys.argv[1] == "cancel")
        patch.setattr(_supervisor_spawn, "_supervisor_argv", probe.argv)
        patch.setattr(_supervisor_spawn, "_control_socket", control)
        try:
            asyncio.run(probe.drive(str(Path(directory) / "writer.sock")))
            probe.assert_resources_released()
            assert retained_control, "the fixture must retain the silent peer"
            for fd in retained_control:
                os.fstat(fd)
            outcomes = [event.group_outcome for event in probe.events]
            assert GroupTeardownOutcome.SUPERVISED_RECORD_MISSING in outcomes, outcomes
            log = messages.getvalue()
            assert "cuprum.supervised_record_missing" in log, log
        finally:
            probe.close()
            for fd in retained_control:
                os.close(fd)
print("silent_attachment_verified")
"""


@pytest.mark.parametrize("mode", ["error", "cancel"])
def test_silent_attachment_cleanup_returns_under_an_independent_watchdog(
    mode: str,
) -> None:
    """A blocked host event loop must fail the outer process watchdog."""
    result = run_isolated_sync_probe(_DRIVER, [mode, _SUPERVISOR])
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "silent_attachment_verified" in result.stdout, result.stdout
