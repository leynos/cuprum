"""Contracts for supervised signal requests and their fallback path."""

from __future__ import annotations

import signal
import typing as typ

from cuprum import _supervisor_signal_routing
from cuprum._supervisor_signal_routing import _route_supervisor_signal

if typ.TYPE_CHECKING:
    import asyncio
    import socket

    import pytest

from cuprum.unittests._supervisor_review_support import _AsyncioDelegate


def test_channel_failure_falls_back_to_the_matching_delegate_signal(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An unavailable channel uses the delegate signal matching the request."""
    parent, _child = socket_pair
    delegate = _AsyncioDelegate()
    observed: list[tuple[str, bool]] = []

    def reject_request(control: socket.socket, *, force: bool) -> None:
        """Record the request and refuse its delivery."""
        observed.append(("channel", force))
        message = "control channel is unavailable"
        raise OSError(message)

    def terminate() -> None:
        """Record the graceful fallback."""
        observed.append(("terminate", False))

    def kill() -> None:
        """Record the forced fallback."""
        observed.append(("kill", True))

    monkeypatch.setattr(
        _supervisor_signal_routing,
        "send_terminate_request",
        reject_request,
    )
    monkeypatch.setattr(delegate, "terminate", terminate, raising=False)
    monkeypatch.setattr(delegate, "kill", kill, raising=False)

    _route_supervisor_signal(
        signal.SIGTERM,
        control=parent,
        delegate=typ.cast("asyncio.subprocess.Process", delegate),
    )
    _route_supervisor_signal(
        signal.SIGKILL,
        control=parent,
        delegate=typ.cast("asyncio.subprocess.Process", delegate),
    )

    assert observed == [
        ("channel", False),
        ("terminate", False),
        ("channel", True),
        ("kill", True),
    ], (
        "channel failure must retain graceful and forced fallback routing, "
        f"got {observed!r}"
    )


def test_a_failed_delegate_fallback_does_not_replace_the_channel_failure(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A refused fallback remains suppressed after the channel error."""
    parent, _child = socket_pair
    delegate = _AsyncioDelegate()

    def reject_request(control: socket.socket, *, force: bool) -> None:
        """Refuse the request so the delegate's forced fallback runs."""
        message = "control channel is unavailable"
        raise OSError(message)

    def reject_kill() -> None:
        """Refuse the fallback signal too."""
        message = "delegate is unavailable"
        raise OSError(message)

    monkeypatch.setattr(
        _supervisor_signal_routing,
        "send_terminate_request",
        reject_request,
    )
    monkeypatch.setattr(delegate, "kill", reject_kill, raising=False)

    _route_supervisor_signal(
        signal.SIGKILL,
        control=parent,
        delegate=typ.cast("asyncio.subprocess.Process", delegate),
    )
