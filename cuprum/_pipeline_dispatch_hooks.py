"""Test-only override hooks for inter-stage stream dispatch.

These exist so dispatch tests can force each seam — descriptor extraction,
the Rust FD path, the Python fallback, and the pipeline-capability probe —
without building a wheel or a real transport. They live in their own module so
``cuprum._pipeline_streams`` stays within its size budget and the production
dispatch path reads without a test-only preamble between its helpers.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc


@dc.dataclass(slots=True)
class _PumpStreamDispatchTestHooks:
    """Test-only overrides for stream dispatch."""

    force_fd_extraction_failure: bool = False
    on_rust_fd_path_attempt: cabc.Callable[[], None] | None = None
    raw_fd_extractor: (
        cabc.Callable[[asyncio.StreamReader | asyncio.StreamWriter | None], int | None]
        | None
    ) = None
    python_pump: (
        cabc.Callable[
            [asyncio.StreamReader | None, asyncio.StreamWriter | None],
            cabc.Awaitable[None],
        ]
        | None
    ) = None
    # ``None`` means probe the installed wheel. Tests that drive the native
    # seams set it explicitly, because they patch the submission rather than
    # building a wheel with the pipeline entry point.
    pipeline_pump_available: bool | None = None


_PUMP_STREAM_DISPATCH_TEST_HOOKS = _PumpStreamDispatchTestHooks()


def configure_pump_stream_dispatch_for_testing(
    *,
    force_fd_extraction_failure: bool = False,
    on_rust_fd_path_attempt: cabc.Callable[[], None] | None = None,
    raw_fd_extractor: (
        cabc.Callable[[asyncio.StreamReader | asyncio.StreamWriter | None], int | None]
        | None
    ) = None,
    python_pump: (
        cabc.Callable[
            [asyncio.StreamReader | None, asyncio.StreamWriter | None],
            cabc.Awaitable[None],
        ]
        | None
    ) = None,
) -> None:
    """Configure explicit test hooks for ``_pump_stream_dispatch``."""
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.force_fd_extraction_failure = (
        force_fd_extraction_failure
    )
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.on_rust_fd_path_attempt = on_rust_fd_path_attempt
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.raw_fd_extractor = raw_fd_extractor
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.python_pump = python_pump


def set_pipeline_pump_available_for_testing(*, available: bool | None) -> None:
    """Force the pipeline-capability probe for tests that patch the seams.

    Such a test never builds a wheel with the new entry point, so the real
    probe would decline before the seam it means to exercise. ``None``
    restores probing the installed extension.

    Parameters
    ----------
    available : bool | None
        The forced answer, or ``None`` to probe for real.
    """
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.pipeline_pump_available = available


def reset_pump_stream_dispatch_for_testing() -> None:
    """Reset ``_pump_stream_dispatch`` test hooks to defaults."""
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.force_fd_extraction_failure = False
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.on_rust_fd_path_attempt = None
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.raw_fd_extractor = None
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.python_pump = None
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.pipeline_pump_available = None


__all__ = [
    "_PUMP_STREAM_DISPATCH_TEST_HOOKS",
    "_PumpStreamDispatchTestHooks",
    "configure_pump_stream_dispatch_for_testing",
    "reset_pump_stream_dispatch_for_testing",
    "set_pipeline_pump_available_for_testing",
]
