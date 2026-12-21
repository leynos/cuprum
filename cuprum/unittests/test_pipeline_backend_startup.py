"""Backend configuration errors surface before an EOF-reading pipeline starts."""

from __future__ import annotations

from unittest import mock

import pytest

from cuprum import ScopeConfig, _pipeline_internals, scoped
from cuprum._testing import set_rust_availability_for_testing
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
def test_missing_backend_never_spawns_stages(
    timeout: float | None,
    *,
    as_bytes: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend resolution fails within startup before any subprocess is created."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    set_rust_availability_for_testing(is_available=False)
    environment = build_python_catalogue_env()
    python = environment.builder
    pipeline = python("-c", "print('OK')") | python(
        "-c", "import sys; sys.stdin.read()"
    )
    spawn = mock.AsyncMock()
    monkeypatch.setattr(_pipeline_internals, "_spawn_pipeline_processes", spawn)
    run = pipeline.run_bytes_sync if as_bytes else pipeline.run_sync
    with (
        scoped(ScopeConfig(allowlist=frozenset([environment.program]))),
        pytest.raises(ImportError, match="CUPRUM_STREAM_BACKEND"),
    ):
        run(timeout=timeout)
    spawn.assert_not_awaited()
