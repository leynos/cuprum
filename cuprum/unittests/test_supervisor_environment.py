"""Preserve host locale and opaque environment bytes across supervision."""

from __future__ import annotations

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed isolated probe.
import sys

from cuprum.unittests._supervised_descendants_support import _linux_only

_DRIVER = r"""
import os
from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.sh import ExecutionContext, ProcessGroupPolicy
program = Program("/usr/bin/env")
make = sh.make(program, catalogue=ProgramCatalogue.from_programs(program))
# Mutate only this isolated host after Python has completed locale coercion.
os.environ['LC_CTYPE'] = 'C'
os.environb[b'CUPRUM_OPAQUE'] = b'\xff'

for policy in (ProcessGroupPolicy.INHERIT, ProcessGroupPolicy.SUPERVISE_DESCENDANTS):
    result = make("-0").run_bytes_sync(
        context=ExecutionContext(process_group=policy), timeout=10,
        output=RunOutputOptions(capture=True))
    entries = result.stdout.split(b"\0")
    assert b"LC_CTYPE=C" in entries, "command locale changed"
    assert b"CUPRUM_OPAQUE=\xff" in entries, "opaque value changed"
    explicit = make("-0").run_bytes_sync(
        context=ExecutionContext(process_group=policy, env={"CUPRUM_EXPLICIT": "only"}),
        timeout=10, output=RunOutputOptions(capture=True))
    entries = explicit.stdout.split(b"\0")
    assert b"CUPRUM_EXPLICIT=only" in entries, "explicit environment lost"
"""


@_linux_only
def test_supervision_preserves_the_hosts_inherited_environment() -> None:
    """The supervisor's interpreter must not coerce the command environment."""
    environment = os.environ.copy()
    environment.pop("LC_ALL", None)
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter argv.
        [sys.executable, "-c", _DRIVER],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
