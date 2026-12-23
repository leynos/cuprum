"""Scoped synthetic descriptors for public native-pump behaviour tests."""

from __future__ import annotations

import asyncio
import contextlib
import os
import typing as typ

from cuprum import _pipeline_streams
from cuprum._pipeline_dispatch_hooks import _PumpStreamDispatchDependencies
from cuprum._pipeline_stream_fds import _ReaderPause
from cuprum._testing import (
    install_pump_dispatch_overrides,
    set_rust_availability_for_testing,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

    from cuprum._pipeline_pump_entry import PipelinePumpBackend


def _permit_synthetic_pause(scoped_monkeypatch: pytest.MonkeyPatch) -> None:
    """Permit test-owned descriptors even after the reader transport closes."""
    original_pause_reader = _pipeline_streams._pause_reader_transport

    def pause_reader_for_synthetic(
        reader: asyncio.StreamReader,
    ) -> _ReaderPause:
        """Permit a closing-reader decline for test-owned descriptors."""
        pause = original_pause_reader(reader)
        if pause.closing_transport:
            return _ReaderPause()
        return pause

    scoped_monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        pause_reader_for_synthetic,
    )


@contextlib.contextmanager
def force_synthetic_native_pump_path(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pipeline_backend: PipelinePumpBackend | None = None,
) -> cabc.Generator[_PumpStreamDispatchDependencies, None, None]:
    """Route a test-owned pipe pair through the otherwise unsupported native path.

    The synthetic descriptors do not come from the reader transport, so a
    reader whose transport has already closed is still permitted here; a real
    hand-off keeps its closing-reader decline.

    Parameters
    ----------
    monkeypatch
        Pytest patch manager used to scope synthetic platform and dispatch hooks.
    pipeline_backend
        Optional explicit native backend; ``None`` probes the installed
        extension.

    Yields
    ------
    _PumpStreamDispatchDependencies
        Dispatch dependencies carrying the synthetic descriptor extractor.
    """
    reader_pipe_fd, writer_pipe_fd = os.pipe()
    extracted_fds: list[int] = []

    def duplicate_for_extraction(pipe_fd: int) -> int:
        """Return an extraction-only duplicate that outlives no test context."""
        extracted_fd = os.dup(pipe_fd)
        extracted_fds.append(extracted_fd)
        return extracted_fd

    def extract_raw_fd(
        stream: asyncio.StreamReader | asyncio.StreamWriter | None,
    ) -> int | None:
        """Return the pipe descriptor owned by the synthetic stream role."""
        match stream:
            case asyncio.StreamReader():
                return duplicate_for_extraction(reader_pipe_fd)
            case asyncio.StreamWriter():
                return duplicate_for_extraction(writer_pipe_fd)
            case _:
                return None

    try:
        with monkeypatch.context() as scoped_monkeypatch:
            scoped_monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
            scoped_monkeypatch.setattr(
                _pipeline_streams,
                "_native_pump_supported_on_platform",
                lambda: True,
            )
            _permit_synthetic_pause(scoped_monkeypatch)
            try:
                dependencies = _PumpStreamDispatchDependencies(
                    raw_fd_extractor=extract_raw_fd,
                )
                install_pump_dispatch_overrides(
                    scoped_monkeypatch,
                    pipeline_backend=pipeline_backend,
                    dependencies=dependencies,
                )
                set_rust_availability_for_testing(is_available=True)
                yield dependencies
            finally:
                set_rust_availability_for_testing(is_available=None)
    finally:
        for fd in (*extracted_fds, reader_pipe_fd, writer_pipe_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
