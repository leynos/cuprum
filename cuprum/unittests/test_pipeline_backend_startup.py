"""Backend configuration errors surface before an EOF-reading pipeline starts."""

from __future__ import annotations

from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cuprum import ScopeConfig, _pipeline_internals, _pipeline_streams, scoped
from cuprum._backend import StreamBackend, get_stream_backend
from cuprum._testing import (
    force_python_pump_fallback,
    set_rust_availability_for_testing,
)
from cuprum.sh import Pipeline
from cuprum.unittests._pump_stream_dispatch_support import clear_backend_caches
from tests.helpers.catalogue import build_python_catalogue_env
from tests.helpers.supervised_scenario import run_scenario

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


@pytest.mark.parametrize(
    ("backend", "expected"), [("rust", "ImportError"), ("python", "OK")]
)
def test_missing_backend_with_eof_reader(backend: str, expected: str) -> None:
    """A forced missing backend fails without a pipeline timeout or stranded reader."""
    result = run_scenario(
        backend,
        module="tests.helpers.stream_backend_scenario",
        env={"CUPRUM_STREAM_BACKEND": backend},
    )
    assert result.ok, f"{backend} pipeline must settle without rescue: {result!r}"
    assert result.stdout.strip() == expected, (
        f"{backend} pipeline must report {expected!r}: {result!r}"
    )


@pytest.mark.parametrize("timeout", [None, 6.0])
@pytest.mark.parametrize("as_bytes", [False, True], ids=["text", "bytes"])
@settings(max_examples=12, deadline=None)
@example(consumers=["import sys; sys.stdin.read()"])
@given(
    consumers=st.lists(
        st.sampled_from([
            "pass",
            "import sys; sys.stdin.read()",
            "import sys; sys.stdout.write(sys.stdin.read())",
        ]),
        min_size=1,
        max_size=5,
    )
)
def test_missing_backend_never_spawns_stages(
    timeout: float | None,
    *,
    as_bytes: bool,
    consumers: list[str],
) -> None:
    """Missing Rust prevents launch regardless of the downstream commands."""
    set_rust_availability_for_testing(is_available=False)
    environment = build_python_catalogue_env()
    python = environment.builder
    source = python("-c", "print('OK')")
    pipeline = Pipeline((source, *(python("-c", code) for code in consumers)))
    spawn = mock.AsyncMock()
    run = pipeline.run_bytes_sync if as_bytes else pipeline.run_sync
    with (
        mock.patch.dict("os.environ", CUPRUM_STREAM_BACKEND="rust"),
        mock.patch.object(_pipeline_internals, "_spawn_pipeline_processes", spawn),
        scoped(ScopeConfig(allowlist=frozenset([environment.program]))),
        pytest.raises(ImportError, match="CUPRUM_STREAM_BACKEND"),
    ):
        run(timeout=timeout)
    spawn.assert_not_awaited()


@settings(max_examples=8, deadline=None)
@example(selected=StreamBackend.PYTHON, hops=2)
@example(selected=StreamBackend.RUST, hops=2)
@given(
    selected=st.sampled_from([StreamBackend.PYTHON, StreamBackend.RUST]),
    hops=st.integers(min_value=1, max_value=4),
)
def test_each_hop_uses_the_startup_backend(
    selected: StreamBackend,
    hops: int,
) -> None:
    """Every hop honours startup even when a later lookup would disagree."""
    ambient = (
        StreamBackend.RUST if selected is StreamBackend.PYTHON else StreamBackend.PYTHON
    )
    native_attempts = hops if selected is StreamBackend.RUST else 0
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", ambient.value)
        set_rust_availability_for_testing(is_available=True)
        assert get_stream_backend() is ambient, "the control must oppose startup"
        resolve = mock.Mock(return_value=selected)
        monkeypatch.setattr(_pipeline_internals, "get_stream_backend", resolve)
        attempts = mock.AsyncMock(wraps=_pipeline_streams._try_rust_pump)
        monkeypatch.setattr(_pipeline_streams, "_try_rust_pump", attempts)
        transfers = force_python_pump_fallback(monkeypatch)
        environment = build_python_catalogue_env()
        python = environment.builder
        source = python("-c", "import sys; sys.stdout.write('payload')")
        relay = python("-c", "import sys; sys.stdout.write(sys.stdin.read())")
        with scoped(ScopeConfig(allowlist=frozenset([environment.program]))):
            result = Pipeline((source,) + (relay,) * hops).run_sync(timeout=10)

    resolve.assert_called_once_with()
    assert attempts.await_count == native_attempts, (
        f"{selected} must govern all hops despite the {ambient} setting"
    )
    assert transfers["calls"] == hops, "all hops must transfer through Python"
    assert result.stdout == "payload", "all hops must preserve the payload"
