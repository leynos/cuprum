"""Generated cleanup-round properties for the supervisor's subtree teardown.

The cleanup loop rescans after every round, shares one graceful window, and
escalates compelled children after it. These properties generate process trees
whose members independently honour or ignore ``SIGTERM`` and assert the
invariants a round loop must keep:

- every signalled identifier came from the scanned child set;
- no child receives ``SIGKILL`` without an earlier ``SIGTERM``; and
- the loop settles every child the fake table can end.

Strategies: up to six child identifiers, one graceful flag per child, a grace
in ``[0, 2]`` seconds, and a forced-request flag. The default Hypothesis
example budget is used.
"""

from __future__ import annotations

import signal

from hypothesis import given
from hypothesis import strategies as st

from cuprum._supervisor_cleanup import _Ledger
from cuprum._supervisor_cleanup_round import _run_cleanup
from cuprum.unittests._supervisor_cleanup_support import (
    _Clock,
    _FakeTree,
    _hooks,
)


@st.composite
def _trees(
    draw: st.DrawFn,
) -> tuple[frozenset[int], dict[int, bool]]:
    """Draw a child set and one graceful flag per child."""
    pids = draw(st.sets(st.integers(min_value=1, max_value=32), max_size=6))
    flags = draw(st.lists(st.booleans(), min_size=len(pids), max_size=len(pids)))
    return frozenset(pids), dict(zip(sorted(pids), flags, strict=True))


def _assert_signals(name_only: _FakeTree, pids: frozenset[int]) -> None:
    """Assert every signal names a generated child and escalates in order."""
    signalled = {pid for pid, _ in name_only.kills}
    assert signalled <= pids, (
        f"cleanup signalled a process outside the scan; got {signalled - pids!r}"
    )
    for pid in pids:
        signals = [number for target, number in name_only.kills if target == pid]
        if signal.SIGKILL not in signals:
            continue
        first_kill = signals.index(signal.SIGKILL)
        assert signal.SIGTERM in signals[:first_kill], (
            f"child {pid} was compelled without an earlier graceful signal"
        )


@given(
    tree=_trees(),
    grace=st.floats(
        min_value=0.0,
        max_value=2.0,
        allow_nan=False,
        allow_infinity=False,
    ),
    force=st.booleans(),
)
def test_each_generated_tree_is_signalled_and_settled(
    tree: tuple[frozenset[int], dict[int, bool]],
    grace: float,
    force: bool,
) -> None:
    """Every generated tree is settled without signalling outside the scan."""
    pids, graceful = tree
    fake = _FakeTree(live=set(pids), statuses={}, graceful=graceful)
    cleanup = _run_cleanup(
        _Ledger(command_pid=-1),
        grace=grace,
        force=force,
        hooks=_hooks(fake, _Clock()),
    )

    _assert_signals(fake, pids)
    assert not fake.live, f"the fake table still holds children: {fake.live!r}"
    assert cleanup.survivors == (), (
        f"a removable tree must settle without survivors; got {cleanup.survivors!r}"
    )
