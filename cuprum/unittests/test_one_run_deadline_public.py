"""The one-budget timeout contract, exercised through the public API.

`test_one_run_deadline.py` pins the arithmetic at the production helpers; this
module pins the *observable* behaviour at the boundary a caller actually uses —
`SafeCmd.run_sync(timeout=...)` and its async twin — because a private helper
can satisfy the arithmetic while the public call still refunds time the setup
already spent.

The decisive case is a run whose budget is largely consumed before the child is
awaited. With the defect, the exit wait restarted a fresh ``timeout`` and the
call returned at roughly *twice* the configured budget; with the fix it returns
within the configured budget. The assertion is intentionally loose — "the call
finished well inside two configured budgets" — so it is not a latency benchmark
and does not flake on a loaded host, while still failing the pre-fix behaviour
by a wide margin.

A control case runs a child that exits at once with an unspent budget, so a fix
that made every call expire would fail rather than pass.
"""

from __future__ import annotations

import asyncio
import time
import typing as typ

import pytest

from cuprum import TimeoutExpired
from cuprum.sh import ExecutionContext, RunOutputOptions
from tests.helpers.catalogue import python_builder as build_python_builder

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.sh import SafeCmd

# The configured budget for the expiry cases. Small enough that the test is
# quick, large enough that process start-up on a loaded host fits inside it.
_BUDGET_S = 2.0
# The "refunded" defect returned at roughly twice the budget, so anything under
# this ceiling is unambiguously the fixed behaviour and anything at or above it
# is the defect. It is far from the budget itself, so host jitter cannot cross
# it in either direction.
_REFUND_CEILING_S = 1.75 * _BUDGET_S


@pytest.fixture(scope="module")
def python_builder() -> cabc.Callable[..., SafeCmd]:
    """Provide a builder for commands that run the current interpreter.

    Returns
    -------
    collections.abc.Callable[..., SafeCmd]
        A builder that creates ``SafeCmd`` instances for this interpreter.
    """
    return build_python_builder()


def _sleep_script(seconds: float) -> str:
    """Return a ``-c`` payload that sleeps for *seconds*."""
    return f"import time; time.sleep({seconds})"


def test_run_sync_spends_one_budget_from_the_sampled_start(
    python_builder: cabc.Callable[..., SafeCmd],
) -> None:
    """A sync run that overruns returns within the budget, not a refunded one.

    The child sleeps well past the budget, so the exit wait must expire. Before
    the fix it started a *fresh* full timeout after the spawn, so the call
    returned near twice the budget; the fix spends the remainder from the one
    sampled start, so the call returns within the budget.
    """
    command = python_builder("-c", _sleep_script(30))
    context = ExecutionContext(cancel_grace=0.05)

    started = time.perf_counter()
    with pytest.raises(TimeoutExpired) as exc_info:
        command.run_sync(
            timeout=_BUDGET_S,
            context=context,
            output=RunOutputOptions(capture=False),
        )
    elapsed = time.perf_counter() - started

    assert exc_info.value.timeout == pytest.approx(_BUDGET_S), (
        "the exception must report the configured timeout, not the remainder"
    )
    assert elapsed < _REFUND_CEILING_S, (
        "the run refunded its budget: it returned after "
        f"{elapsed:.2f}s for a {_BUDGET_S:.2f}s timeout, which is the "
        "fresh-timeout-at-the-exit-wait defect"
    )


def test_run_spends_one_budget_from_the_sampled_start(
    python_builder: cabc.Callable[..., SafeCmd],
) -> None:
    """The async twin obeys the same one-budget contract as ``run_sync``."""
    command = python_builder("-c", _sleep_script(30))
    context = ExecutionContext(cancel_grace=0.05)

    async def drive() -> float:
        """Run the command and return the wall-clock seconds it took."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(TimeoutExpired) as exc_info:
            await command.run(
                timeout=_BUDGET_S,
                context=context,
                output=RunOutputOptions(capture=False),
            )
        assert exc_info.value.timeout == pytest.approx(_BUDGET_S), (
            "the async path must also report the configured timeout"
        )
        return loop.time() - started

    elapsed = asyncio.run(drive())

    assert elapsed < _REFUND_CEILING_S, (
        "the async run refunded its budget: it returned after "
        f"{elapsed:.2f}s for a {_BUDGET_S:.2f}s timeout"
    )


def test_unspent_budget_exits_cleanly(
    python_builder: cabc.Callable[..., SafeCmd],
) -> None:
    """A child that finishes inside an unspent budget does not raise.

    This is the control for the expiry cases: a fix that made every run expire
    would still pass them, so a case that must *succeed* is what separates the
    two.
    """
    command = python_builder("-c", "print('done')")

    result = command.run_sync(
        timeout=10.0,
        output=RunOutputOptions(capture=True, echo=False),
    )

    assert result.ok, (
        f"a child that exits inside its budget must succeed, got {result!r}"
    )
    assert result.stdout == "done\n", (
        f"the child's output must be captured unchanged, got {result.stdout!r}"
    )
