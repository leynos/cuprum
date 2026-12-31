"""Supervised communicate and shim entry-point contracts."""

from __future__ import annotations

import asyncio
import logging
import time
import typing as typ

from cuprum._supervisor_record import _SupervisorRecord

if typ.TYPE_CHECKING:
    import socket

    import pytest

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum._supervisor_process import _SupervisedProcess
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _FinalReader,
    _posix_only,
    _SettledDelegate,
    _Stdin,
)

pytestmark = _posix_only


def test_communicate_settles_the_status_without_a_transport(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """``communicate()`` must not rely on the delegate's asyncio transport."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _FinalReader()),
            clock=time.monotonic,
        ),
    )

    stdout, stderr = asyncio.run(process.communicate())

    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"communicate() must settle the command's status; got {process.returncode!r}"
    )


def test_communicate_closes_stdin_without_input(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A piped stdin is closed even when communicate() has nothing to write."""
    stdin = _Stdin()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _FinalReader()),
            clock=time.monotonic,
        ),
    )

    asyncio.run(process.communicate())

    assert stdin.closed, "communicate() must close a piped stdin even without input"


def test_communicate_forwards_non_empty_input(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The supplied payload reaches stdin and the command's status survives."""
    stdin = _Stdin()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _FinalReader()),
            clock=time.monotonic,
        ),
    )

    stdout, stderr = asyncio.run(process.communicate(b"payload"))

    assert stdin.written == b"payload", (
        f"the payload must reach stdin unchanged; got {stdin.written!r}"
    )
    assert stdin.closed, "communicate() must close stdin after the write"
    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"the command's status must survive the write; got {process.returncode!r}"
    )


def test_communicate_settles_when_stdin_closes_early(
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An early stdin close is reported, and the command's result survives."""
    stdin = _Stdin(BrokenPipeError())
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _FinalReader()),
            clock=time.monotonic,
        ),
    )

    with caplog.at_level(
        logging.WARNING,
        logger="cuprum._supervisor_pipes",
    ):
        stdout, stderr = asyncio.run(process.communicate(b"payload"))

    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"an early stdin close must not replace the command's status; got "
        f"{process.returncode!r}"
    )
    assert "cuprum.supervised_stdin_closed" in caplog.text, (
        f"the early close must be reported; got {caplog.messages!r}"
    )


def test_the_supervise_shim_installs_the_package_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supervisor shim registers its stub before importing the runtime.

    Running the shim by path in a fresh interpreter must not execute
    ``cuprum/__init__.py``: the supervisor needs only the standard library, and
    a full package import would add hundreds of milliseconds to every
    supervised spawn. The stub is what makes the later runtime import resolve
    to just this directory.
    """
    import cuprum._supervise as shim

    installed: list[bool] = []
    seen_at_runtime: list[bool] = []
    original = shim._install_package_stub

    def record() -> None:
        """Record that the stub ran, then install it as the shim would."""
        installed.append(True)
        original()

    def runtime_main(_argv: list[str]) -> int:
        """Record whether the stub was installed before the runtime started."""
        seen_at_runtime.append(bool(installed))
        return 0

    monkeypatch.setattr(shim, "_install_package_stub", record)
    monkeypatch.setattr("cuprum._supervisor_runtime.main", runtime_main)

    status = shim.main(["--descriptor-fd=1"])

    assert status == 0, f"the shim must report the runtime status; got {status!r}"
    assert installed == [True], "the shim must install the package stub once"
    assert seen_at_runtime == [True], (
        "the shim must install the package stub before starting the runtime"
    )


def test_the_supervise_shim_keeps_an_existing_package_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim never replaces a ``cuprum`` entry that already exists.

    Importing the shim as ``cuprum._supervise`` finds the real package already
    registered, and the stub is a ``setdefault`` for exactly that reason: a
    replacement would swap the imported package out from under its own caller.
    """
    import sys as _sys

    import cuprum._supervise as shim

    sentinel = typ.cast("typ.Any", object())
    seen: list[object] = []

    def passthrough(argv: list[str] | None = None) -> int:
        """Record the argv the runtime received and report success."""
        seen.append(argv)
        return 0

    # Patch first, then substitute the module entry: the shim's own import of
    # the runtime is already bound, and the ``setdefault`` is what this checks.
    monkeypatch.setattr("cuprum._supervisor_runtime.main", passthrough)
    monkeypatch.setitem(_sys.modules, "cuprum", sentinel)

    assert shim.main(["--x=1"]) == 0, "the shim must report the runtime status"
    assert _sys.modules["cuprum"] is sentinel, (
        "the shim must not replace an existing cuprum entry"
    )
    assert seen, "the shim must reach the runtime"
    assert seen[0] == ["--x=1"], (
        f"the shim must pass argv through unchanged; got {seen!r}"
    )
