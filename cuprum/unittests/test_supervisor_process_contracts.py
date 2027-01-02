"""Supervised-process control and output-transport contracts.

The supervisor wrapper forwards graceful terminates, refuses signals its
control protocol cannot carry, and closes whichever output transports exist.
"""

from __future__ import annotations

import signal
import time
import typing as typ

import pytest

from cuprum._supervisor_record import _SupervisorRecord

if typ.TYPE_CHECKING:
    import asyncio
    import socket

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum._supervisor_process import (
    _SupervisedProcess,
)
from cuprum._supervisor_protocol import _FrameDecoder
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _AsyncioDelegate,
    _posix_only,
)

pytestmark = _posix_only


def test_terminate_sends_the_graceful_request(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """``terminate()`` asks the supervisor for the graceful phase."""
    parent, child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _AsyncioDelegate()),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", None),
            clock=time.monotonic,
        ),
    )

    process.terminate()

    child.settimeout(1.0)
    messages = _FrameDecoder().feed(child.recv(65536))

    assert messages == [{"type": "terminate", "force": False}], (
        f"the supervisor must receive a graceful terminate; got {messages!r}"
    )


def test_a_supervised_signal_other_than_term_or_kill_is_refused(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A signal the control protocol cannot carry is refused, not misdelivered."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _AsyncioDelegate()),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", None),
            clock=time.monotonic,
        ),
    )

    with pytest.raises(ValueError, match="can deliver only"):
        process.send_signal(signal.SIGINT)


@pytest.mark.parametrize("missing", ["stdout", "stderr"], ids=["stdout", "stderr"])
def test_close_output_transports_handles_an_absent_stream(
    missing: str,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An absent fallback stream is skipped rather than raising."""
    parent, _child = socket_pair
    delegate = _AsyncioDelegate()
    setattr(delegate, missing, None)
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", delegate),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", None),
            clock=time.monotonic,
        ),
    )

    process.close_output_transports()

    present = "stderr" if missing == "stdout" else "stdout"
    assert getattr(delegate, present)._transport.closed, (
        f"the present {present} transport must still close"
    )
