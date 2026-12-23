"""Preserve direct-spawn signal and invalid-input semantics through supervision."""

from __future__ import annotations

import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed isolated signal probe.
import sys
from unittest import mock

import pytest

from cuprum import _supervisor_supervision as supervision
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_protocol import _Failure, _SpawnRequest, decode_record
from cuprum.unittests._supervisor_review_support import _posix_only


@pytest.mark.parametrize(
    ("argv", "env"),
    [(("bad\0argv",), None), ((sys.executable,), (("bad=key", "value"),))],
)
def test_invalid_spawn_input_keeps_value_error(
    argv: tuple[str, ...], env: tuple[tuple[str, str], ...] | None
) -> None:
    """Popen input rejection remains a pre-command ValueError at the host."""
    request = _SpawnRequest(argv=argv, env=env, cwd=None, grace=0.1)
    with mock.patch.object(supervision, "reclaim_after_failure") as reclaim:
        message = supervision._run_command(mock.Mock(), request, [])
    reclaim.assert_not_called()
    record = decode_record(message)
    assert isinstance(record, _Failure), f"expected an input failure: {record!r}"
    assert record.is_pre_command, f"no process was created: {record!r}"
    with pytest.raises(ValueError, match=r"null byte|environment variable name"):
        _raise_failure(record, argv)


@_posix_only
@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_ignored_signal_survives_supervisor_install_and_restore(name: str) -> None:
    """The supervisor and its child retain inherited ignored dispositions."""
    script = f"""
import signal, sys
from cuprum import _supervisor_signals as signals
from cuprum._supervisor_supervision import _spawn_command
from cuprum._supervisor_records import _SpawnRequest
number = signal.{name}
signal.signal(number, signal.SIG_IGN)
pipe = signals.install_signal_handlers({{'terminate': False}})
try:
    child = _spawn_command(_SpawnRequest(argv=(sys.executable, '-c',
        'import signal; assert signal.getsignal(signal.{name}) == signal.SIG_IGN'),
        env=None, cwd=None, grace=0.1))
    assert child.wait(timeout=5) == 0, 'child lost ignored signal'
finally:
    signals.restore_signal_handlers(pipe)
assert signal.getsignal(number) == signal.SIG_IGN, 'restore lost ignored signal'
"""
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed signal probe.
        [sys.executable, "-c", script],
        capture_output=True,
        timeout=10,
        check=False,
        shell=False,
    )
    assert result.returncode == 0, result.stderr
