"""Exercise retained worker capabilities across PID reuse and process exit."""

from __future__ import annotations

import os
import signal
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed process used to prove descriptor ownership.
import sys
import typing as typ

import pytest

from cuprum.unittests import _supervised_descendants_support as support
from cuprum.unittests import _supervised_worker_ownership as ownership
from tests.helpers import _worker_capabilities as worker_owner
from tests.helpers.worker_owner import WorkerOwner

if typ.TYPE_CHECKING:
    from pathlib import Path


def _send_descriptor(owner: WorkerOwner, pid: int, descriptor: int) -> None:
    """Queue one retained capability, leaving its lifetime to the receiver."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.connect(owner.address)
        payload = f"fd {pid}\n".encode("ascii")
        sent = socket.send_fds(channel, [payload], [descriptor])
        channel.sendall(payload[sent:])


class _SameTickReuse:
    """Model different process capabilities behind one reused PID and start tick."""

    def __init__(self, directory: Path) -> None:
        """Create distinct pinned objects and identical legacy process metadata."""
        self.pid = 4242
        self.start_tick = 123
        self.marker = directory / "worker.pid"
        self.marker.write_text(str(self.pid), encoding="ascii")
        self.marker.with_name(self.marker.name + ".identity").write_text(
            str(self.start_tick), encoding="ascii"
        )
        self.original = directory / "original"
        self.replacement = directory / "replacement"
        self.original.write_text("old worker", encoding="ascii")
        self.replacement.write_text("replacement worker", encoding="ascii")
        self.opened: list[int] = []
        self.signalled: list[int] = []

    def open_replacement(self, pid: int, *_args: object) -> int:
        """Bind a fresh PID lookup to the replacement, as the kernel now would."""
        assert pid == self.pid, "the lookup must address the reused numeric PID"
        self.opened.append(pid)
        return os.open(self.replacement, os.O_RDONLY)

    def read_start_tick(self, pid: int, **_kwargs: object) -> int:
        """Return the replacement's indistinguishable legacy start tick."""
        assert pid == self.pid, "the replacement must reuse the recorded PID"
        return self.start_tick

    def validate_original(self, descriptor: int, pid: int) -> None:
        """Require the transferred stand-in to retain the original object."""
        assert pid == self.pid, "the transferred handle must retain its worker label"
        assert os.fstat(descriptor).st_ino == self.original.stat().st_ino, (
            "descriptor transfer must preserve the original object identity"
        )

    def signal(self, descriptor: int, _signal: int) -> None:
        """Record capability identity without sending any real process signal."""
        self.signalled.append(os.fstat(descriptor).st_ino)


@pytest.mark.skipif(os.name != "posix", reason="uses Unix descriptor transfer")
def test_same_tick_pid_reuse_cannot_replace_the_retained_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Equal PID and start ticks cannot redirect cleanup to a replacement."""
    model = _SameTickReuse(tmp_path)
    owner = WorkerOwner()
    try:
        with model.original.open("rb") as retained:
            _send_descriptor(owner, model.pid, retained.fileno())
        monkeypatch.setattr(ownership, "_owner_for", lambda _marker: owner)
        monkeypatch.setattr(worker_owner, "_validate_pidfd", model.validate_original)
        monkeypatch.setattr(os, "pidfd_open", model.open_replacement, raising=False)
        monkeypatch.setattr(signal, "pidfd_send_signal", model.signal, raising=False)
        monkeypatch.setattr(
            support, "_process_start_time", model.read_start_tick, raising=False
        )
        result = support.kill_recorded_worker(model.marker, context="same-tick reuse")
        assert result == model.pid, "cleanup must retain the recorded worker label"
        assert not model.opened, "cleanup must never reacquire a process handle by PID"
        assert model.signalled == [model.original.stat().st_ino], (
            "cleanup must target the transferred original capability"
        )
        assert model.replacement.stat().st_ino not in model.signalled, (
            "the replacement must remain untouched despite equal legacy identity"
        )
    finally:
        owner.close()


@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux pidfds")
def test_a_worker_can_transfer_its_own_handle_before_exiting() -> None:
    """A transferred pidfd still stops the live worker after its sender closes it."""
    script = """
import os, socket, sys, time
fd = os.pidfd_open(os.getpid())
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
    channel.connect(sys.argv[1])
    payload = f"fd {os.getpid()}\\n".encode("ascii")
    sent = socket.send_fds(channel, [payload], [fd])
    channel.sendall(payload[sent:])
os.close(fd)
time.sleep(60)
"""
    owner = WorkerOwner()
    try:
        with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed fixture interpreter.
            [sys.executable, "-c", script, owner.address],
        ) as process:
            try:
                assert (
                    owner.stop(process.pid, context="real worker transfer")
                    == process.pid
                ), "the receiver must confirm the worker that transferred its pidfd"
                assert process.wait(timeout=5.0) == -signal.SIGKILL, (
                    "cleanup must stop the live worker through its retained descriptor"
                )
                assert (
                    owner.stop(process.pid, context="repeated cleanup") == process.pid
                ), "repeated cleanup must not signal a reaped PID again"
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5.0)
    finally:
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="uses Unix descriptor transfer")
def test_a_retained_handle_is_not_used_for_a_different_readiness_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mismatched readiness marker reports uncertainty without signalling."""
    target = tmp_path / "worker"
    target.write_text("worker", encoding="ascii")
    sent: list[int] = []
    monkeypatch.setattr(worker_owner, "_validate_pidfd", lambda _fd, _pid: None)
    monkeypatch.setattr(
        worker_owner, "_signal_pidfd", lambda fd, _deadline: sent.append(fd)
    )
    owner = WorkerOwner()
    try:
        with target.open("rb") as retained:
            _send_descriptor(owner, 42, retained.fileno())
        with pytest.raises(RuntimeError, match="readiness PID differs"):
            owner.stop(43, context="mismatched readiness")
        assert not sent, "an unconfirmed readiness PID must never authorize a signal"
    finally:
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="uses Unix ownership channels")
@pytest.mark.parametrize("frame_first", [False, True])
def test_a_completed_guardian_confirms_cleanup_after_its_pid_can_be_reused(
    monkeypatch: pytest.MonkeyPatch,
    frame_first: bool,
) -> None:
    """An exited guardian's queued completion never causes a fresh PID lookup."""
    expected_pid = 4242
    payload = f"own {expected_pid}\n".encode("ascii")
    receive = socket.recv_fds

    def limit_first_read(
        channel: socket.socket, size: int, count: int, flags: int = 0
    ) -> tuple[bytes, list[int], int, object]:
        """Exercise both coalesced completion and a separate completion read."""
        return receive(
            channel, min(size, len(payload)) if frame_first else size, count, flags
        )

    def reject_pid_lookup(*_args: object, **_kwargs: object) -> typ.Never:
        """Fail if completion tries to acquire or signal a numeric PID."""
        pytest.fail("a completed guardian must not authorize any PID operation")

    monkeypatch.setattr(socket, "recv_fds", limit_first_read)
    monkeypatch.setattr(os, "pidfd_open", reject_pid_lookup, raising=False)
    monkeypatch.setattr(os, "kill", reject_pid_lookup)
    owner = WorkerOwner()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.connect(owner.address)
            channel.sendall(payload + b"done")
        assert (
            owner.stop(expected_pid, context="already retired worker") == expected_pid
        ), "queued guardian completion must confirm its original worker was reaped"
        owner.close()
        assert (
            owner.stop(expected_pid, context="repeated retired cleanup") == expected_pid
        ), "an already closed retired owner must remain idempotent"
    finally:
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="uses Unix ownership channels")
def test_a_guardian_exit_without_cleanup_confirmation_is_reported() -> None:
    """An unconfirmed dead guardian cannot silently establish worker cleanup."""
    owner = WorkerOwner()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.connect(owner.address)
            channel.sendall(b"own 4242\n")
        with pytest.raises(RuntimeError, match="did not confirm cleanup"):
            owner.stop(4242, context="lost guardian")
    finally:
        owner.close()
