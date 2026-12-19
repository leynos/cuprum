"""Unit integration tests for pump-stream dispatch backend selection.

These tests exercise the dispatch layer used by pipeline pumping to verify
backend overrides, forced fallback to Python, and forced-rust error handling.
"""

from __future__ import annotations

import asyncio
import os
import typing as typ

import pytest

from cuprum import _pipeline_streams
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum._pipeline_stream_fds import _pause_reader_transport, _ReaderPause
from cuprum._testing import set_rust_availability_for_testing
from cuprum.pump_events import (
    PumpEvent,
    RustPumpDeclineReason,
    RustPumpHandoffOutcome,
)
from cuprum.pump_observation import observe_pump
from cuprum.unittests._pump_stream_dispatch_support import clear_backend_caches

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")

_ABSENT_BACKEND = PipelinePumpBackend(PipelinePumpAvailability.ABSENT)


def _missing_capability_dependencies(
    calls: dict[str, int],
) -> _PumpStreamDispatchDependencies:
    """Build dependencies that record fallback work without touching FDs."""

    def extract(stream: asyncio.StreamReader | asyncio.StreamWriter | None) -> int:
        """Record descriptor extraction and return a stand-in FD."""
        del stream
        calls["extractions"] += 1
        return 7

    async def fake_pump(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
        *,
        read_size: int,
    ) -> None:
        """Record the Python fallback pump invocation."""
        del reader, writer, read_size
        calls["python_pump"] += 1
        await asyncio.sleep(0)

    def on_rust_fd_path_attempt() -> None:
        """Record that extraction was reached before the capability veto."""
        calls["rust_fd_path_attempts"] += 1

    return _PumpStreamDispatchDependencies(
        on_rust_fd_path_attempt=on_rust_fd_path_attempt,
        raw_fd_extractor=extract,
        python_pump=fake_pump,
    )


def _forbid_native_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if capability rejection pauses or acquires descriptors."""

    def unexpected_handoff(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Fail if a missing capability still pauses or duplicates descriptors."""
        msg = "a missing pipeline capability must decline before the hand-off"
        raise AssertionError(msg)

    monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        unexpected_handoff,
    )
    monkeypatch.setattr(
        _pipeline_streams,
        "_acquire_rust_pump_worker_fds",
        unexpected_handoff,
    )


class _DispatchCase(typ.TypedDict):
    """Parametrized backend mode and expected call counts for dispatch tests."""

    backend_env: str
    rust_available: bool | None
    force_fd_extraction_failure: bool
    expected_rust_fd_attempts: int


class TestPumpStreamDispatch:
    """Unit integration tests for ``_pump_stream_dispatch`` selection paths."""

    @pytest.mark.parametrize(
        "case",
        [
            pytest.param(
                _DispatchCase(
                    backend_env="python",
                    rust_available=None,
                    force_fd_extraction_failure=False,
                    expected_rust_fd_attempts=0,
                ),
                id="forced-python",
            ),
            pytest.param(
                _DispatchCase(
                    backend_env="rust",
                    rust_available=True,
                    force_fd_extraction_failure=True,
                    expected_rust_fd_attempts=1,
                ),
                id="rust-fd-extraction-fails",
            ),
        ],
    )
    def test_dispatch_falls_back_to_python(
        self,
        monkeypatch: pytest.MonkeyPatch,
        case: _DispatchCase,
    ) -> None:
        """Python pump is used when forced or when Rust FD extraction fails.

        Parameters
        ----------
        monkeypatch : pytest.MonkeyPatch
            Fixture used to override environment variables.
        case : _DispatchCase
            Parameterized backend mode and expected call counts.
        """
        backend_env = case["backend_env"]
        rust_available = case["rust_available"]
        force_fd_extraction_failure = case["force_fd_extraction_failure"]
        expected_rust_fd_attempts = case["expected_rust_fd_attempts"]
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", backend_env)
        monkeypatch.setattr(
            _pipeline_streams,
            "_native_pump_supported_on_platform",
            lambda: True,
        )
        if rust_available is not None:
            set_rust_availability_for_testing(is_available=rust_available)

        calls = {"rust_fd_path_attempts": 0, "python_pump": 0}

        async def fake_pump(
            reader: asyncio.StreamReader | None,
            writer: asyncio.StreamWriter | None,
            *,
            read_size: int,
        ) -> None:
            """Stand in for the Python pump and record that it ran."""
            del reader, writer, read_size
            await asyncio.sleep(0)
            calls["python_pump"] += 1

        def on_rust_fd_path_attempt() -> None:
            """Record that the Rust FD-extraction path was attempted."""
            calls["rust_fd_path_attempts"] += 1

        dependencies = _PumpStreamDispatchDependencies(
            force_fd_extraction_failure=force_fd_extraction_failure,
            on_rust_fd_path_attempt=on_rust_fd_path_attempt,
            python_pump=fake_pump,
        )
        reader = typ.cast("asyncio.StreamReader", object())
        writer = typ.cast("asyncio.StreamWriter", object())
        asyncio.run(
            _pipeline_streams._pump_stream_dispatch(
                reader,
                writer,
                dispatch=make_pump_dispatch_plan(
                    pipeline_backend=_ABSENT_BACKEND, dependencies=dependencies
                ),
            )
        )

        assert calls["rust_fd_path_attempts"] == expected_rust_fd_attempts, (
            f"expected {expected_rust_fd_attempts} Rust FD extraction attempt(s), "
            f"got {calls['rust_fd_path_attempts']}"
        )
        assert calls["python_pump"] == 1, "expected Python pump to handle the dispatch"

    def test_dispatch_declines_unsupported_native_platform_before_rust_work(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Unsupported platforms fall back without touching native-pump seams."""
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
        monkeypatch.setattr(
            _pipeline_streams,
            "_native_pump_supported_on_platform",
            lambda: False,
        )
        set_rust_availability_for_testing(is_available=True)
        calls = {"python_pump": 0}
        events: list[PumpEvent] = []

        async def fake_pump(
            reader: asyncio.StreamReader | None,
            writer: asyncio.StreamWriter | None,
            *,
            read_size: int,
        ) -> None:
            """Record the fallback pump invocation."""
            del reader, writer, read_size
            calls["python_pump"] += 1
            await asyncio.sleep(0)

        def unexpected_rust_work() -> None:
            """Fail if platform rejection reaches the Rust FD path."""
            msg = "unsupported platforms must not start the Rust FD path"
            raise AssertionError(msg)

        def unexpected_raw_fd_extraction(
            stream: asyncio.StreamReader | asyncio.StreamWriter | None,
        ) -> int | None:
            """Fail if platform rejection reaches raw descriptor extraction."""
            del stream
            msg = "unsupported platforms must not extract raw descriptors"
            raise AssertionError(msg)

        dependencies = _PumpStreamDispatchDependencies(
            on_rust_fd_path_attempt=unexpected_rust_work,
            raw_fd_extractor=unexpected_raw_fd_extraction,
            python_pump=fake_pump,
        )
        reader = typ.cast("asyncio.StreamReader", object())
        writer = typ.cast("asyncio.StreamWriter", object())
        with observe_pump(events.append):
            asyncio.run(
                _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=_ABSENT_BACKEND, dependencies=dependencies
                    ),
                )
            )

        assert calls["python_pump"] == 1, "the Python pump must handle fallback"
        assert events == [
            PumpEvent(
                phase="declined",
                reason=RustPumpDeclineReason.PLATFORM_UNSUPPORTED,
            )
        ], "platform rejection must emit one bounded decline event"

    def test_dispatch_declines_missing_pipeline_capability_before_handoff(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A wheel without the pipeline entry falls back before touching FDs."""
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
        monkeypatch.setattr(
            _pipeline_streams,
            "_native_pump_supported_on_platform",
            lambda: True,
        )
        set_rust_availability_for_testing(is_available=True)
        calls = {"python_pump": 0, "rust_fd_path_attempts": 0, "extractions": 0}
        events: list[PumpEvent] = []
        dependencies = _missing_capability_dependencies(calls)
        _forbid_native_handoff(monkeypatch)
        reader = typ.cast("asyncio.StreamReader", object())
        writer = typ.cast("asyncio.StreamWriter", object())
        with observe_pump(events.append):
            asyncio.run(
                _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=_ABSENT_BACKEND, dependencies=dependencies
                    ),
                )
            )

        assert calls == {
            "python_pump": 1,
            "rust_fd_path_attempts": 1,
            "extractions": 2,
        }, f"unexpected capability-fallback dispatch work: {calls!r}"
        assert events == [
            PumpEvent(
                phase="declined",
                reason=RustPumpDeclineReason.PIPELINE_PUMP_UNAVAILABLE,
            )
        ], "a missing pipeline capability must emit its bounded decline event"

    def test_dispatch_reports_native_load_failure_separately_from_absent(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A broken native installation is reported as a load failure."""
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
        monkeypatch.setattr(
            _pipeline_streams,
            "_native_pump_supported_on_platform",
            lambda: True,
        )
        set_rust_availability_for_testing(is_available=True)
        calls = {"python_pump": 0}
        events: list[PumpEvent] = []

        async def fake_pump(
            reader: asyncio.StreamReader | None,
            writer: asyncio.StreamWriter | None,
            *,
            read_size: int,
        ) -> None:
            """Record the Python fallback pump invocation."""
            del reader, writer, read_size
            calls["python_pump"] += 1
            await asyncio.sleep(0)

        dependencies = _PumpStreamDispatchDependencies(
            raw_fd_extractor=lambda _stream: 7,
            python_pump=fake_pump,
        )
        load_error = ImportError("native extension unavailable")
        backend = PipelinePumpBackend(
            PipelinePumpAvailability.LOAD_FAILED,
            load_error=load_error,
        )
        reader = typ.cast("asyncio.StreamReader", object())
        writer = typ.cast("asyncio.StreamWriter", object())
        with observe_pump(events.append):
            asyncio.run(
                _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend, dependencies=dependencies
                    ),
                )
            )

        assert calls["python_pump"] == 1, (
            "a native load failure must still fall back to the Python pump"
        )
        assert (
            PumpEvent(
                phase="declined",
                reason=RustPumpDeclineReason.NATIVE_LOAD_FAILED,
            )
            in events
        ), f"expected the load-failure decline event, got {events!r}"
        assert (
            PumpEvent(
                phase="handoff",
                outcome=RustPumpHandoffOutcome.NATIVE_LOAD_FAILED,
            )
            in events
        ), f"expected the load-failure handoff outcome, got {events!r}"

    def test_dispatch_raises_import_error_when_rust_forced_but_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Forced Rust mode surfaces ImportError when extension is unavailable.

        Parameters
        ----------
        monkeypatch : pytest.MonkeyPatch
            Fixture used to override environment variables.
        """
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
        set_rust_availability_for_testing(is_available=False)

        calls = {"python_pump": 0}

        async def fake_pump(
            reader: asyncio.StreamReader | None,
            writer: asyncio.StreamWriter | None,
            *,
            read_size: int,
        ) -> None:
            """Stand in for the Python pump and record that it ran."""
            del reader, writer, read_size
            await asyncio.sleep(0)
            calls["python_pump"] += 1

        dependencies = _PumpStreamDispatchDependencies(python_pump=fake_pump)
        reader = typ.cast("asyncio.StreamReader", object())
        writer = typ.cast("asyncio.StreamWriter", object())
        with pytest.raises(ImportError, match="CUPRUM_STREAM_BACKEND"):
            asyncio.run(
                _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=_ABSENT_BACKEND, dependencies=dependencies
                    ),
                )
            )

        assert calls["python_pump"] == 0, (
            "Python pump should not run when forced Rust is unavailable"
        )

    def test_dispatch_forwards_explicit_read_size_to_python_pump(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The pipeline dispatch seam forwards a benchmark read size unchanged."""
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "python")
        observed: list[int] = []

        async def fake_pump(
            reader: asyncio.StreamReader | None,
            writer: asyncio.StreamWriter | None,
            *,
            read_size: int,
        ) -> None:
            """Record the dispatched size without touching stream endpoints."""
            del reader, writer
            observed.append(read_size)
            await asyncio.sleep(0)

        dependencies = _PumpStreamDispatchDependencies(python_pump=fake_pump)
        reader = typ.cast("asyncio.StreamReader", object())
        writer = typ.cast("asyncio.StreamWriter", object())

        asyncio.run(
            _pipeline_streams._pump_stream_dispatch(
                reader,
                writer,
                dispatch=make_pump_dispatch_plan(
                    pipeline_backend=_ABSENT_BACKEND,
                    dependencies=dependencies,
                    read_size=17,
                ),
            )
        )

        assert observed == [17], (
            "the dispatch seam must retain the explicit benchmark read size, "
            f"got {observed}"
        )


class TestTestOwnedDescriptorHandoff:
    """A closing-reader decline yields only to the test-owned descriptor seam."""

    @staticmethod
    def _closing_pause() -> _ReaderPause:
        """Return the decline a closing reader transport produces."""
        return _ReaderPause(
            decline_reason=RustPumpDeclineReason.READER_PAUSE_FAILED,
            closing_transport=True,
        )

    def test_closing_pause_stays_declined_without_a_test_extractor(self) -> None:
        """A real hand-off keeps refusing a reader whose transport is closing."""
        dependencies = _PumpStreamDispatchDependencies()
        assert not dependencies.permit_closing_reader, (
            "production dispatch must not permit a closing reader"
        )
        closing = self._closing_pause()

        permitted = _pipeline_streams._permit_test_owned_descriptor_handoff(
            closing,
            permit_closing_reader=dependencies.permit_closing_reader,
        )

        assert permitted is closing, (
            "without a stubbed supply the decline must pass through untouched"
        )
        assert not permitted.may_hand_off, "a closing reader cannot lend its FD"
        assert permitted.decline_reason is RustPumpDeclineReason.READER_PAUSE_FAILED, (
            "the unstubbed decline must keep its pause-failure reason"
        )

    def test_closing_pause_is_permitted_for_a_test_owned_extractor(self) -> None:
        """The seam lends its own descriptors, so the closing veto cannot apply."""
        dependencies = _PumpStreamDispatchDependencies(
            raw_fd_extractor=lambda _s: 7,
            permit_closing_reader=True,
        )
        permitted = _pipeline_streams._permit_test_owned_descriptor_handoff(
            self._closing_pause(),
            permit_closing_reader=dependencies.permit_closing_reader,
        )

        assert permitted.may_hand_off, "a stubbed supply must permit the hand-off"
        assert permitted.decline_reason is None, (
            "a permitted hand-off must drop the decline reason"
        )
        assert permitted.resume is None, (
            "nothing was paused, so the permitted verdict carries no resume"
        )

    @pytest.mark.skipif(os.name == "nt", reason="Unix read-pipe close contract")
    def test_real_closing_transport_is_permitted_for_a_test_extractor(self) -> None:
        """The real pause producer, not just a hand-built one, reaches the seam.

        The cases above construct ``_ReaderPause`` themselves, so a change to
        the transport inspection that produces it would leave them green. This
        case closes an actual transport and gives its pause to the seam.
        """

        async def exercise() -> _ReaderPause:
            """Close a live read-pipe transport and take the pause it yields."""
            reader_fd, writer_fd = os.pipe()
            try:
                with os.fdopen(reader_fd, "rb", buffering=0) as read_pipe:
                    reader = asyncio.StreamReader()
                    protocol = asyncio.StreamReaderProtocol(reader)
                    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                        lambda: protocol, read_pipe
                    )
                    transport.close()
                    return _pause_reader_transport(reader)
            finally:
                os.close(writer_fd)

        pause = asyncio.run(exercise())

        assert pause.closing_transport, (
            "the real producer must mark the close the seam may overrule"
        )
        assert not pause.may_hand_off, "a closing transport must first decline"

        permitted = _pipeline_streams._permit_test_owned_descriptor_handoff(
            pause,
            permit_closing_reader=True,
        )

        assert permitted.may_hand_off, (
            "the stubbed descriptor supply must overrule the closing decline"
        )
        assert permitted.decline_reason is None, (
            "a permitted hand-off must drop the decline reason"
        )
