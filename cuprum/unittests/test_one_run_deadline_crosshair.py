r"""CrossHair contracts for the one-run-deadline arithmetic.

`cuprum._subprocess_deadline._remaining_budget` is the pure kernel behind the
one budget a Cuprum run spends: the exit wait, the streamed post-exit boundary,
and the line-stream collect all reach it through `_deadline_for_collection`. The
defect it was extracted from is a restart, so the property that must hold is
that the remainder is exactly `configured_timeout - (now - started_at)`.

`test_one_run_deadline.py` pins that property at chosen instants and drives the
real helpers; this module verifies it symbolically over a bounded integer
domain, so a confirmed result is a statement about every state CrossHair
explored rather than about the values a test happened to pick. The two layers
are complementary and both are kept.

The domain is deliberately tiny — timeouts over `0..2` and starts over `0..1` —
because CrossHair's `check_states(CONFIRMED)` path runs under a 20-second
per-path budget, and a wider domain cannot be exhausted inside it. The integers
are also passed to the kernel *uncast*: an earlier draft wrapped each in
`float()`, which made CrossHair reason about float-to-int conversions and pushed
every contract past the budget as `CANNOT_CONFIRM`. The production subtraction
is exact for small integers, so the symbolic result is about the algebra.

That bound is also the module's honest limit: an integer model says nothing
about the *float* boundary where the production clock meets the event-loop
clock, and nothing about IEEE-754 edge values. Those remain the deterministic
clock tests' job. What is established here is the algebra — that the remainder
is the timeout less the elapsed time — which is exactly the statement a reset
violates.

Non-vacuity is checked, not assumed. Alongside the contract on the real kernel,
this module proves two defect kernels *violate* it: one that resets to a
constant full budget, and one that re-bases the budget at a later phase
boundary. A contract that neither kernel broke would be vacuous. The reset
kernel is the reason an equality is used rather than only monotonicity: a
constant remainder never increases, so a non-increasing contract would pass on
the very defect this work removes.

Run these symbolically with either::

    uv run pytest cuprum/unittests/test_one_run_deadline_crosshair.py
    uv run crosshair check \\
        cuprum/unittests/test_one_run_deadline_crosshair.py \\
        --analysis_kind=PEP316

At import time this module probes CrossHair availability using the shared
helpers in `_crosshair_support.py`. Only a missing dependency (``ImportError``)
or a tracer that cannot handle the interpreter (``TraceException``) degrades to
a skip; every other failure, and any available-but-unconfirmed CrossHair result,
fails the test rather than being downgraded to a warning.
"""

from __future__ import annotations

import importlib
import typing as typ

import pytest

from cuprum._subprocess_deadline import _remaining_budget
from cuprum.unittests._crosshair_support import (
    _crosshair_unavailable_symbols,
    _warn_crosshair_unavailable,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_CROSSHAIR_PROBE_EXCEPTIONS: tuple[type[BaseException], ...] = (BaseException,)

# CrossHair's C-level tracer must support every bytecode opcode the running
# interpreter emits, so importing the integration can raise
# ``crosshair.tracers.TraceException`` (not ``ImportError``) on an interpreter
# whose opcode set it does not yet handle. Probe here and degrade to skipping
# rather than hard-coding a version gate that must be revised whenever CrossHair
# catches up.
try:
    importlib.import_module("crosshair.core_and_libs")
    from crosshair.options import AnalysisKind, AnalysisOptionSet
    from crosshair.statespace import MessageType
    from crosshair.test_util import check_states
except _CROSSHAIR_PROBE_EXCEPTIONS as _crosshair_exc:
    (
        _CROSSHAIR_UNAVAILABLE_REASON,
        AnalysisOptionSet,
        AnalysisKind,
        MessageType,
        check_states,
    ) = _crosshair_unavailable_symbols(_crosshair_exc)
    _warn_crosshair_unavailable(_CROSSHAIR_UNAVAILABLE_REASON)
else:
    _CROSSHAIR_UNAVAILABLE_REASON = "CrossHair available"


def _reset_budget(*, configured_timeout: int, started_at: int, now: int) -> int:
    """Return a fresh full budget, as the defect did.

    This is not the shipped kernel. It is the shape of the bug — a wait that
    restarts its clock — kept here so the contract can be shown to reject it.

    Returns
    -------
    int
        The configured timeout, ignoring how much time has elapsed.
    """
    _ = (started_at, now)
    return configured_timeout


def _rebased_budget(*, configured_timeout: int, started_at: int, now: int) -> int:
    """Return a budget measured from a later phase boundary, as a partial reset.

    Measuring from ``started_at + 1`` refunds one unit every time the run
    reaches the exit wait, which is a smaller version of the same defect.

    Returns
    -------
    int
        The timeout less the elapsed time since one unit after the start.
    """
    return configured_timeout - (now - (started_at + 1))


def _shipped_is_exact(timeout: int, started: int, now: int) -> bool:
    """Report whether the shipped kernel returns the timeout less the elapsed time."""
    remaining = _remaining_budget(
        configured_timeout=timeout,
        started_at=started,
        now=now,
    )
    return remaining == timeout - (now - started)


def _reset_is_not_exact(timeout: int, started: int, now: int) -> bool:
    """Report whether the resetting kernel differs from the exact remainder."""
    remaining = _reset_budget(
        configured_timeout=timeout,
        started_at=started,
        now=now,
    )
    return remaining != timeout - (now - started)


def _rebased_is_not_exact(timeout: int, started: int, now: int) -> bool:
    """Report whether the re-based kernel differs from the exact remainder."""
    remaining = _rebased_budget(
        configured_timeout=timeout,
        started_at=started,
        now=now,
    )
    return remaining != timeout - (now - started)


def _exact_contract(timeout: int, started: int, now: int) -> None:
    """CrossHair contract: the shipped kernel is the timeout less elapsed time.

    ``now >= started`` is a genuine premise: a monotonic clock does not run
    backwards, so a run cannot observe an instant earlier than its own start.
    Without it the claim is false at ``now < started``, which is why the
    premise is stated rather than assumed.

    pre: 0 <= timeout <= 2
    pre: 0 <= started <= 1
    pre: 0 <= now <= 1
    pre: now >= started
    post: _shipped_is_exact(timeout, started, now)
    """


def _reset_is_rejected_contract(timeout: int, started: int, now: int) -> None:
    """CrossHair contract: a fresh full budget is not the elapsed-time remainder.

    ``now > started`` is the premise that makes this non-vacuous: at zero
    elapsed time a full budget *is* correct, so the defect is only a defect
    once time has passed. Requiring that keeps the claim from being satisfied
    trivially at the one point where the two kernels agree.

    pre: 0 <= timeout <= 2
    pre: 0 <= started <= 1
    pre: 0 <= now <= 1
    pre: now > started
    post: _reset_is_not_exact(timeout, started, now)
    """


def _rebased_is_rejected_contract(timeout: int, started: int, now: int) -> None:
    """CrossHair contract: a re-based budget is not the elapsed-time remainder.

    pre: 0 <= timeout <= 2
    pre: 0 <= started <= 1
    pre: 0 <= now <= 1
    pre: now >= started
    post: _rebased_is_not_exact(timeout, started, now)
    """


@pytest.mark.crosshair
@pytest.mark.timeout(360)
@pytest.mark.parametrize(
    "contract",
    [
        pytest.param(_exact_contract, id="shipped_is_elapsed_exact"),
        pytest.param(_reset_is_rejected_contract, id="reset_rejected"),
        pytest.param(_rebased_is_rejected_contract, id="rebased_rejected"),
    ],
)
@pytest.mark.skipif(check_states is None, reason=_CROSSHAIR_UNAVAILABLE_REASON)
def test_one_run_deadline_contracts(contract: cabc.Callable[..., None]) -> None:
    """Property: CrossHair verifies the remainder and rejects both defects.

    ``check_states`` requires ``MessageType.CONFIRMED``, so an
    available-but-unconfirmed result (``CANNOT_CONFIRM``) or a refuted
    postcondition (``POST_FAIL``) fails the test rather than being downgraded.
    """
    if check_states is None:
        pytest.skip(_CROSSHAIR_UNAVAILABLE_REASON)
    check_states(
        contract,
        MessageType.CONFIRMED,
        AnalysisOptionSet(
            analysis_kind=(AnalysisKind.PEP316,),
            per_condition_timeout=60,
        ),
    )
