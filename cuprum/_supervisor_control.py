"""Observe the supervisor's control channel and signal wake-up pipe.

The supervisor waits for either a control request or a signal. This module owns
that wait: the selector (which accepts descriptors above the ``select`` limit),
the incremental decoder for framed requests, and the flags a request sets.
Keeping it separate from the cleanup and spawn logic gives each module one
responsibility and keeps the runtime inside the project's module-size ceiling.

Only the standard library is used.
"""

from __future__ import annotations

import dataclasses as dc
import os
import selectors
import typing as typ

from cuprum._supervisor_cleanup import _reap
from cuprum._supervisor_protocol import _FrameDecoder, _ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socket

    from cuprum._supervisor_cleanup import _Ledger

_DRAIN_INTERVAL_S = 0.1


@dc.dataclass(frozen=True, slots=True)
class _Awaiting:
    """The control channel and signal state used while the command runs."""

    control: socket.socket
    wake_fd: int
    flags: dict[str, bool]


@dc.dataclass(slots=True)
class _Received:
    """The requests decoded so far and the decoder that produced them."""

    decoder: _FrameDecoder = dc.field(default_factory=_FrameDecoder)
    messages: list[dict[str, object]] = dc.field(default_factory=list)


def _read_control(awaiting: _Awaiting, received: _Received) -> None:
    """Read one available control batch and record its requests.

    End of stream and a ``terminate`` request both set the termination flag;
    the requests themselves are retained so the forced phase can be chosen. A
    corrupt frame is treated like a host that disappeared: the command still
    exists, so the caller must run cleanup rather than leave the subtree.
    """
    try:
        data = awaiting.control.recv(65536)
    except OSError:
        data = b""
    if not data:
        awaiting.flags["terminate"] = True
        return
    try:
        messages = received.decoder.feed(data)
    except _ProtocolError:
        awaiting.flags["terminate"] = True
        return
    received.messages.extend(messages)
    if any(message.get("type") == "terminate" for message in messages):
        awaiting.flags["terminate"] = True


def _await_command(
    awaiting: _Awaiting,
    ledger: _Ledger,
    received: _Received,
) -> None:
    """Observe control traffic and child exits until the command ends."""
    with selectors.DefaultSelector() as selector:
        selector.register(awaiting.control, selectors.EVENT_READ)
        selector.register(awaiting.wake_fd, selectors.EVENT_READ)
        while ledger.status is None and not awaiting.flags["terminate"]:
            if not _wait_once(selector, awaiting, received):
                # A wait failure must still clean up a command that exists.
                awaiting.flags["terminate"] = True
                break
            # Signals can coalesce. Reap even on a quiet poll, retaining
            # evidence of a failed wait if a later round recovers the status.
            try:
                _reap(ledger)
            except OSError:
                ledger.wait_failed = True


def _wait_once(
    selector: selectors.BaseSelector,
    awaiting: _Awaiting,
    received: _Received,
) -> bool:
    """Observe one selector round; report whether the wait is still healthy."""
    try:
        events = selector.select(_DRAIN_INTERVAL_S)
    except OSError:
        return False
    for key, _ in events:
        _handle_event(key.fileobj, awaiting, received)
    return True


def _handle_event(
    fileobj: object,
    awaiting: _Awaiting,
    received: _Received,
) -> None:
    """Read one ready control or wake-up descriptor."""
    if fileobj is awaiting.control:
        _read_control(awaiting, received)
        return
    # A broken wake pipe can stay readable forever. Enter cleanup as on
    # a failed selector wait instead of spinning until command exit.
    try:
        if not os.read(awaiting.wake_fd, 4096):
            awaiting.flags["terminate"] = True
    except OSError:
        awaiting.flags["terminate"] = True


def _is_forced_terminate(message: cabc.Mapping[str, object]) -> bool:
    """Report whether one request asks for an immediate forced cleanup."""
    return message.get("type") == "terminate" and bool(message.get("force", False))


def _force_requested(messages: cabc.Iterable[cabc.Mapping[str, object]]) -> bool:
    """Report whether any received request asks for immediate cleanup."""
    return any(_is_forced_terminate(message) for message in messages)


__all__ = [
    "_Awaiting",
    "_Received",
    "_await_command",
    "_force_requested",
]
