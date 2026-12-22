"""Decline triggers that route real hops through each native refusal seam."""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum import (
    _pipeline_stream_fds,
    _pipeline_stream_native_cleanup,
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum.unittests._pump_blocking_mode_test_helpers import (
    fail_engage,
    fail_engage_with_value_error,
)
from cuprum.unittests._rust_pump_path_test_helpers import allow_pause, run_raw_fd_pump

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest


def _try_absent_backend_hop(
    monkeypatch: pytest.MonkeyPatch,
    *,
    platform_supported: bool,
) -> None:
    """Attempt a hop with an absent backend and the chosen platform support."""
    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: platform_supported,
    )
    reader = typ.cast("asyncio.StreamReader", object())
    asyncio.run(
        _pipeline_streams._try_rust_pump(
            reader,
            None,
            dispatch=make_pump_dispatch_plan(
                pipeline_backend=PipelinePumpBackend(PipelinePumpAvailability.ABSENT),
                dependencies=_PumpStreamDispatchDependencies(),
            ),
        )
    )


def decline_on_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose platform cannot safely use the native pump."""
    _try_absent_backend_hop(monkeypatch, platform_supported=False)


def decline_on_missing_fds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose streams expose no raw descriptors."""
    _try_absent_backend_hop(monkeypatch, platform_supported=True)


def decline_on_pause_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose reader transport cannot be paused."""
    allow_pause(monkeypatch, may_hand_off=False)
    run_raw_fd_pump()


def _decline_on_blocking_refusal(
    monkeypatch: pytest.MonkeyPatch,
    engage: cabc.Callable[..., object],
) -> None:
    """Route a hop whose blocking seam refuses via ``engage``.

    Asserts the fallback signal as well as driving the path, because a refusal
    that escaped as an exception would never reach the decline seam at all —
    and a caller that then crashed would leave the log and counter assertions
    downstream with nothing to disprove.
    """
    allow_pause(monkeypatch, may_hand_off=True)
    monkeypatch.setattr(_pipeline_stream_fds._BlockingModeGuard, "engage", engage)
    handled = run_raw_fd_pump()
    assert handled is _pipeline_streams._RustHopResult.DECLINED, (
        "a blocking-mode refusal must decline the fast path and fall back to "
        f"the Python pump, found handled={handled!r}"
    )


def decline_on_blocking_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose descriptors cannot be made blocking."""
    _decline_on_blocking_refusal(monkeypatch, fail_engage)


def decline_on_blocking_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose blocking toggle refuses with ``ValueError``."""
    _decline_on_blocking_refusal(monkeypatch, fail_engage_with_value_error)


def decline_on_duplicate_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose worker descriptors cannot be duplicated.

    This is the seam the intermittent native hand-off hang lived on. The
    descriptors are extracted and then re-opened for the worker, so a
    transport that asyncio closes in between makes the re-open fail — an
    ``ENOENT`` from ``/proc/self/fd``, or a ``dup`` refusal off Linux. The
    trigger doubles that refusal out rather than provoking the race, because
    a test that waits for a genuine race reports flaky, not failing.
    """
    allow_pause(monkeypatch, may_hand_off=True)
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_open_native_pump_worker_fds",
        lambda **_kwargs: None,
    )
    handled = run_raw_fd_pump()
    assert handled is _pipeline_streams._RustHopResult.DECLINED, (
        "a duplicate-setup failure must decline the fast path and fall back to "
        f"the Python pump, found handled={handled!r}"
    )


DECLINE_PATHS: tuple[
    tuple[str, cabc.Callable[[pytest.MonkeyPatch], None], str], ...
] = (
    ("unsupported_platform", decline_on_unsupported_platform, "platform_unsupported"),
    ("missing_fds", decline_on_missing_fds, "raw_fd_unavailable"),
    ("pause_failure", decline_on_pause_failure, "reader_pause_failed"),
    ("blocking_failure", decline_on_blocking_failure, "blocking_mode_unavailable"),
    (
        "blocking_value_error",
        decline_on_blocking_value_error,
        "blocking_mode_unavailable",
    ),
    (
        "duplicate_failure",
        decline_on_duplicate_failure,
        "duplicate_fds_unavailable",
    ),
)
"""Each real decline path paired with the ``reason`` it must report.

Two paths share ``blocking_mode_unavailable`` because the blocking seam can
refuse in two ways, and only one of them was originally caught: a hop that met
``ValueError`` there crashed instead of declining, so the reason is pinned for
both refusals rather than for the exception type that happened to be handled.

``duplicate_fds_unavailable`` is separate for the opposite reason: it used to
be a *fatal* hand-off, published as ``duplicate_writer_failed`` and re-raised,
so the reason name is what stops it drifting back to a raise.
"""
