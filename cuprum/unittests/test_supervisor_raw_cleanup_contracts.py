"""Raw-supervisor settlement contracts after an attachment failure.

When the control channel cannot be attached, the raw wait4 supervisor must be
told to clean up and then awaited or killed and reaped within its allowance.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import socket


from cuprum._supervisor_channel import _AsyncFrameReader
from cuprum._supervisor_protocol import _FrameDecoder, encode_frame
from cuprum._wait4_spawn import _request_cleanup, _settle_raw_supervisor
from cuprum.unittests._supervisor_review_support import _linux_only, _posix_only

pytestmark = _posix_only


_NON_BLOCKING = False


class _CountingControlReader(_AsyncFrameReader):
    """Detect an unnecessary wait for EOF after a terminal control record."""

    def __init__(self, control: socket.socket) -> None:
        """Start the real control reader with no reads attempted."""
        super().__init__(control)
        self.reads = 0

    async def next_message(self) -> dict[str, object] | None:
        """Count each read before using the production framed socket reader."""
        self.reads += 1
        return await super().next_message()


class _SettlingRawDelegate:
    """A raw wait4 supervisor double that settles on its own or on a kill."""

    pid = 4_100_009
    returncode: int | None = None

    def __init__(self, *, settle_after_kill: bool = False) -> None:
        """Choose whether a kill is what lets this supervisor exit.

        Without that, the supervisor settles on its own at the first wait,
        which is the cooperative case the allowance exists to bound.
        """
        self._settle_after_kill = settle_after_kill
        if not settle_after_kill:
            self.returncode = 0
        self.waits = 0
        self.killed = False

    def kill(self) -> None:
        """Record the kill and, if configured, let the next wait return."""
        self.killed = True
        if self._settle_after_kill:
            self.returncode = -9

    async def wait(self) -> int:
        """Report the status once the supervisor has settled, else park."""
        self.waits += 1
        if self.returncode is not None:
            return self.returncode
        await asyncio.sleep(3600)
        msg = "the wait must be cancelled by its caller"
        raise AssertionError(msg)


@_linux_only
def test_attachment_failure_sends_a_forced_terminate(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The attachment-failure route asks the supervisor to clean up first."""
    writer, reader = socket_pair
    reader.settimeout(1.0)

    _request_cleanup(writer.fileno())
    messages = _FrameDecoder().feed(reader.recv(65536))

    assert messages == [{"type": "terminate", "force": True}], (
        f"the supervisor must receive a forced terminate; got {messages!r}"
    )


def test_a_reaped_raw_supervisor_is_awaited_without_a_kill(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that settles on its own is awaited and left alone."""
    monkeypatch.setattr(
        "cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S",
        0.5,
    )
    delegate = _SettlingRawDelegate()

    asyncio.run(
        _settle_raw_supervisor(typ.cast("asyncio.subprocess.Process", delegate))
    )

    assert delegate.waits == 1, (
        f"the supervisor must be awaited once; got {delegate.waits}"
    )
    assert not delegate.killed, "a supervisor that settled must not be killed"
    assert not caplog.records, "settlement within the allowance must remain silent"


def test_a_stalled_raw_supervisor_is_killed_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor still running at the allowance is killed, then awaited.

    The attachment-failure route reaches this with the raw wait4 child, which
    the shared supervised teardown cannot settle: it looks for the wrapper that
    only a completed handshake builds, finds none, and reports a delivered stop
    without waiting. Without this path the host would return the attachment
    error with the supervisor still running and never reaped.
    """
    monkeypatch.setattr(
        "cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S",
        0.05,
    )
    monkeypatch.setattr("cuprum._wait4_spawn._FORCED_EXIT_WAIT_S", 0.05)
    delegate = _SettlingRawDelegate(settle_after_kill=True)

    asyncio.run(
        _settle_raw_supervisor(typ.cast("asyncio.subprocess.Process", delegate))
    )

    assert delegate.killed, "a supervisor still running at the allowance must be killed"
    assert delegate.waits >= 2, (
        "the killed supervisor must be awaited again so it is reaped; got "
        f"{delegate.waits} waits"
    )
    assert delegate.returncode is not None, (
        "the killed supervisor must be reaped, not left a zombie"
    )

    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        "an attachment cleanup that exceeds its allowance must be reported"
    )


def test_an_unreaped_raw_supervisor_reports_both_expired_waits(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor surviving the post-kill wait reports failed reclamation."""
    monkeypatch.setattr("cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S", 0.01)
    monkeypatch.setattr("cuprum._wait4_spawn._FORCED_EXIT_WAIT_S", 0.01)
    delegate = _SettlingRawDelegate()
    delegate.returncode = None

    asyncio.run(
        _settle_raw_supervisor(typ.cast("asyncio.subprocess.Process", delegate))
    )

    assert delegate.killed, "the unreaped supervisor must receive a forced kill"
    assert delegate.waits == 2, "both supervisor waits must be attempted"
    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        "the first expired wait must publish its allowance outcome"
    )
    assert "cuprum.supervised_reclaim_failed" in caplog.text, (
        "the second expired wait must publish failed reclamation"
    )


@pytest.mark.parametrize(
    "final_case",
    [
        pytest.param(([], False), id="eof-clean"),
        pytest.param(([4_100_002], False), id="eof-incomplete"),
        pytest.param(([], True), id="retained-peer-clean"),
        pytest.param(([4_100_002], True), id="retained-peer-incomplete"),
    ],
)
def test_raw_settlement_recovers_final_record_within_shared_budget(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
    caplog: pytest.LogCaptureFixture,
    final_case: tuple[list[int], bool],
) -> None:
    """A reaped raw supervisor's known cleanup outcome survives a retained peer."""
    survivors, peer_stays_open = final_case
    monkeypatch.setattr("cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S", 0.02)
    monkeypatch.setattr("cuprum._wait4_spawn._FORCED_EXIT_WAIT_S", 0.02)
    host, peer = socket_pair
    host.setblocking(_NON_BLOCKING)
    peer.sendall(encode_frame({"type": "started", "pid": 4_100_001}))
    peer.sendall(
        encode_frame({
            "type": "final",
            "status": 0,
            "exit_code": 0,
            "usage": None,
            "survivors": survivors,
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": bool(survivors),
            "elapsed_s": 0.01,
            "escalated": False,
        })
    )
    if not peer_stays_open:
        peer.shutdown(1)
    delegate = _SettlingRawDelegate()
    reader = _CountingControlReader(host)

    async def run_case() -> None:
        """Bound the entire settle even when the channel has no EOF."""
        await asyncio.wait_for(
            _settle_raw_supervisor(
                typ.cast("asyncio.subprocess.Process", delegate),
                reader=reader,
            ),
            0.5,
        )

    asyncio.run(run_case())
    assert delegate.waits == 1, "a prompt supervisor must not be reaped twice"
    assert reader.reads == 2, "stop at final instead of waiting for a retained peer EOF"
    assert ("cuprum.supervised_cleanup_incomplete" in caplog.text) is bool(survivors), (
        "report a recovered incomplete final and keep clean cleanup silent"
    )
    assert "supervised_record_missing" not in caplog.text, (
        "retain the known final even when the channel read budget expires"
    )
