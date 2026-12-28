"""Reclaim a directly owned command after isolated supervision fails.

The ledger proves whether the child still needs reaping, so fallback signalling
never reacquires a PID that could already belong to another process.
"""

from __future__ import annotations

import typing as typ

from cuprum._supervisor_cleanup import _cleanup, _Ledger

if typ.TYPE_CHECKING:
    import subprocess

    from cuprum._supervisor_protocol import _SpawnRequest

_COMMAND_REAP_TIMEOUT_S = 1.0


def reclaim_after_failure(
    command: subprocess.Popen[bytes] | None,
    ledger: _Ledger | None,
    request: _SpawnRequest,
) -> bool:
    """Force cleanup after supervision failed, retaining the primary failure.

    Returns
    -------
    bool
        Whether no command needs reaping or its wait has completed. Unexpected
        errors propagate to the supervision boundary after fallback cleanup.
    """
    if command is None or ledger is None:
        # Without a ledger the supervisor cannot prove it still owns the PID.
        return command is None
    try:
        _cleanup(ledger, grace=request.grace, force=True)
    finally:
        if ledger.status is None:
            # The unreaped child still owns its PID. Even a failed kill must
            # allow a bounded wait in case the command exited concurrently.
            _kill_and_wait(command)
    return True


def _kill_and_wait(command: subprocess.Popen[bytes]) -> None:
    """Reap the directly owned child even if it races the last signal."""
    try:
        command.kill()
    finally:
        command.wait(timeout=_COMMAND_REAP_TIMEOUT_S)
