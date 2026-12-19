"""Scoped synthetic descriptors for public native-pump behaviour tests."""

from __future__ import annotations

import asyncio
import contextlib
import os
import typing as typ

from cuprum import _pipeline_streams
from cuprum._pipeline_dispatch_hooks import _PumpStreamDispatchDependencies
from cuprum._testing import (
    install_pump_dispatch_overrides,
    set_rust_availability_for_testing,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

    from cuprum._pipeline_pump_entry import PipelinePumpBackend


@contextlib.contextmanager
def force_synthetic_native_pump_path(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pipeline_backend: PipelinePumpBackend | None = None,
) -> cabc.Iterator[_PumpStreamDispatchDependencies]:
    """Route a test-owned pipe pair through the otherwise unsupported native path.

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
            try:
                dependencies = _PumpStreamDispatchDependencies(
                    raw_fd_extractor=extract_raw_fd,
                    permit_closing_reader=True,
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
