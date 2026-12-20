"""The native pipeline backend is probed only when a Rust hop needs it.

Building a dispatch plan is part of every pipeline, including one selected for
the Python backend. Probing the native extension there made an extensionless or
broken native installation fail Python dispatch, so the plan now carries only
the optional explicit backend and resolution stays at the Rust capability
check. These tests pin both halves: Python dispatch never invokes the loader,
and a deferred Rust plan resolves exactly once when its hop reaches dispatch.
"""

from __future__ import annotations

import asyncio
import functools
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import ScopeConfig, _pipeline_streams, _streams_rs, scoped, sh
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    _PumpStreamDispatchPlan,
    make_pump_dispatch_plan,
)
from cuprum._testing import set_rust_availability_for_testing
from cuprum.unittests._pump_stream_dispatch_support import (
    PumpCallCounts,
    _fake_python_fallback,
    _nonblocking_pipe_pair,
    _record_acquired_worker_fds,
    _run_with_inline_executor,
    _skip_reader_drain,
    clear_backend_caches,
)
from cuprum.unittests._pump_stream_dispatch_transport_support import (
    _FdTransport,
    _ReaderWithoutPause,
    _WriterWithoutPause,
)
from tests.helpers.catalogue import python_catalogue

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


def _failing_native_loader() -> mock.Mock:
    """Return a loader that fails if Python dispatch probes the native module."""

    def forbid_load() -> typ.NoReturn:
        """Fail if anything tries to load the native pipeline extension."""
        msg = "Python dispatch must not load the native pipeline extension"
        raise AssertionError(msg)

    return mock.Mock(side_effect=forbid_load)


_DEFERRED_LOAD_FAILURE_MESSAGE = "native loader failed"


class _NativeWithPipelinePump:
    """Native-module double exposing only the pipeline pump entry point."""

    def __init__(
        self,
        pump: cabc.Callable[[int, int], tuple[int, bool]],
    ) -> None:
        """Expose ``pump`` under the pipeline entry point's name."""
        self.rust_pump_pipeline_stream = staticmethod(pump)


def _recording_native_pump(
    pump_calls: list[tuple[int, int]],
) -> cabc.Callable[[int, int], tuple[int, bool]]:
    """Return a pump double that records calls and consumes its writer FD."""

    def fake_native_pump(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
        """Record the worker call and consume its writer duplicate."""
        pump_calls.append((reader_fd, writer_fd))
        os.close(writer_fd)
        return 0, False

    return fake_native_pump


def _enable_deferred_rust_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Select Rust and report platform support for deferred-resolution tests."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: True,
    )
    set_rust_availability_for_testing(is_available=True)


def _install_native_pipeline_loader(
    monkeypatch: pytest.MonkeyPatch,
    pump: cabc.Callable[[int, int], tuple[int, bool]],
) -> mock.Mock:
    """Install a loader returning a pipeline-pump-only native module double."""
    loader = mock.Mock(return_value=_NativeWithPipelinePump(pump))
    monkeypatch.setattr(_streams_rs, "_load_native", loader)
    return loader


def _pipe_stream_pair(
    read_fd: int,
    write_fd: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Build pause-free reader and writer doubles over a pipe pair."""
    reader = typ.cast("asyncio.StreamReader", _ReaderWithoutPause(read_fd))
    writer = typ.cast("asyncio.StreamWriter", _WriterWithoutPause(write_fd))
    return reader, writer


def _deferred_dispatch_plan(
    reader: asyncio.StreamReader,
    read_fd: int,
    write_fd: int,
    calls: PumpCallCounts,
) -> _PumpStreamDispatchPlan:
    """Build a plan whose pipeline backend resolves only during dispatch."""
    dependencies = _PumpStreamDispatchDependencies(
        raw_fd_extractor=lambda stream: read_fd if stream is reader else write_fd,
        python_pump=functools.partial(_fake_python_fallback, calls=calls),
    )
    return make_pump_dispatch_plan(dependencies=dependencies)


def _run_deferred_rust_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    plan: _PumpStreamDispatchPlan,
) -> None:
    """Dispatch a deferred Rust plan with an inline executor."""
    monkeypatch.setattr(
        _pipeline_streams,
        "_close_stream_writer",
        lambda _writer: asyncio.sleep(0),
    )
    asyncio.run(
        _run_with_inline_executor(
            _pipeline_streams._pump_stream_dispatch(
                reader,
                writer,
                dispatch=plan,
            )
        )
    )


def _failing_deferred_loader(calls: list[str]) -> cabc.Callable[[], object]:
    """Return a loader that records its call and raises ``RuntimeError``."""

    def fail_native_load() -> object:
        """Model a loader failure other than ``ImportError``."""
        calls.append("load")
        raise RuntimeError(_DEFERRED_LOAD_FAILURE_MESSAGE)

    return fail_native_load


def _build_pause_recording_reader(
    read_fd: int,
) -> tuple[asyncio.StreamReader, _FdTransport]:
    """Build a reader whose transport records pause and resume calls."""
    reader = asyncio.StreamReader()
    transport = _FdTransport(read_fd)
    reader.set_transport(typ.cast("asyncio.BaseTransport", transport))
    return reader, transport


async def _dispatch_raw_fd_handoff(
    read_fd: int,
    write_fd: int,
    transport_holder: list[_FdTransport],
) -> None:
    """Call the raw-FD hand-off inside its loop and retain the transport."""
    reader, transport = _build_pause_recording_reader(read_fd)
    transport_holder.append(transport)
    await _pipeline_streams._pump_over_raw_fds(
        reader=reader,
        writer=None,
        handoff=_pipeline_streams._RustPumpHandoff(
            reader_fd=read_fd,
            writer_fd=write_fd,
            cleanup_grace_s=0.5,
        ),
        dispatch=make_pump_dispatch_plan(
            dependencies=_PumpStreamDispatchDependencies(),
        ),
    )


def test_python_dispatch_never_probes_the_native_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Python-selected dispatch with a deferred plan leaves native loading alone."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "python")
    loader = _failing_native_loader()
    monkeypatch.setattr(_streams_rs, "_load_native", loader)
    pump_calls = {"python_pump": 0}

    async def fake_pump(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
        *,
        read_size: int,
    ) -> None:
        """Record the Python fallback pump invocation."""
        del reader, writer, read_size
        pump_calls["python_pump"] += 1
        await asyncio.sleep(0)

    plan = make_pump_dispatch_plan(
        dependencies=_PumpStreamDispatchDependencies(python_pump=fake_pump),
    )
    assert loader.call_count == 0, (
        "building a plan for Python dispatch must not probe the native loader"
    )

    asyncio.run(
        _pipeline_streams._pump_stream_dispatch(
            typ.cast("asyncio.StreamReader", object()),
            typ.cast("asyncio.StreamWriter", object()),
            dispatch=plan,
        )
    )

    assert loader.call_count == 0, (
        "Python dispatch must never load the native pipeline extension"
    )
    assert pump_calls["python_pump"] == 1, (
        "the Python pump must carry the hop even when the native loader would fail"
    )


def test_public_python_pipeline_never_loads_the_native_extension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A public pipeline in Python mode completes with a failing native loader."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "python")
    loader = _failing_native_loader()
    monkeypatch.setattr(_streams_rs, "_load_native", loader)
    catalogue, python_program = python_catalogue()
    python = sh.make(python_program, catalogue=catalogue)
    producer = python("-c", "import sys; sys.stdout.write('python backend')")
    consumer = python(
        "-c",
        "import sys; sys.stdout.write(sys.stdin.read().upper())",
    )

    with scoped(ScopeConfig(allowlist=frozenset([python_program]))):
        result = (producer | consumer).run_sync(timeout=5.0)

    assert loader.call_count == 0, (
        "the public Python pipeline path must not probe the native loader"
    )
    assert result.stdout == "PYTHON BACKEND", (
        "the Python pipeline must carry the payload without the native backend"
    )
    assert [stage.exit_code for stage in result.stages] == [0, 0], (
        "both stages must complete when the native loader is unavailable"
    )


def test_rust_dispatch_resolves_the_deferred_backend_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred Rust plan resolves the native backend exactly once at dispatch."""
    _enable_deferred_rust_runtime(monkeypatch)
    pump_calls: list[tuple[int, int]] = []
    loader = _install_native_pipeline_loader(
        monkeypatch,
        _recording_native_pump(pump_calls),
    )
    calls: PumpCallCounts = {"rust_pump": 0, "python_pump": 0}

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        reader, writer = _pipe_stream_pair(read_fd, write_fd)
        plan = _deferred_dispatch_plan(reader, read_fd, write_fd, calls)
        assert plan.pipeline_backend is None, (
            "a plan without an explicit backend must defer native resolution"
        )
        assert loader.call_count == 0, (
            "building the deferred Rust plan must not load the native module"
        )
        _run_deferred_rust_dispatch(monkeypatch, reader, writer, plan)

    assert loader.call_count == 1, (
        "deferred Rust dispatch must resolve the native backend exactly once, "
        f"got {loader.call_count}"
    )
    assert len(pump_calls) == 1, (
        f"the resolved native pump must run once, got {len(pump_calls)} calls"
    )
    assert calls["python_pump"] == 0, (
        "the resolved native pump must carry the hop without Python fallback"
    )


def test_direct_deferred_resolution_failure_leaves_no_handoff_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred loader error must fail before touching the hand-off state."""
    loader_calls: list[str] = []
    monkeypatch.setattr(
        _streams_rs,
        "_load_native",
        _failing_deferred_loader(loader_calls),
    )
    monkeypatch.setattr(
        _pipeline_streams,
        "_drain_reader_buffer",
        _skip_reader_drain,
    )
    acquired_fds = _record_acquired_worker_fds(monkeypatch)

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        transports: list[_FdTransport] = []
        with pytest.raises(RuntimeError, match=_DEFERRED_LOAD_FAILURE_MESSAGE):
            asyncio.run(_dispatch_raw_fd_handoff(read_fd, write_fd, transports))

        assert len(loader_calls) == 1, (
            "the deferred plan must probe the loader exactly once"
        )
        assert not acquired_fds, (
            "resolution failure must happen before acquiring worker descriptors"
        )
        assert not os.get_blocking(read_fd), (
            "resolution failure must leave the reader's blocking mode unchanged"
        )
        assert not os.get_blocking(write_fd), (
            "resolution failure must leave the writer's blocking mode unchanged"
        )

    transport = transports[0]
    assert transport.pause_calls == 0, (
        "resolution failure must not pause the reader before it can fail"
    )
    assert transport.resume_calls == 0, (
        "resolution failure must not need to resume an untouched reader"
    )
