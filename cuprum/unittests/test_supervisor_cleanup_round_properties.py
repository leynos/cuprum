"""Generated cleanup-round properties for the supervisor's subtree teardown.

The cleanup loop rescans after every round, shares one graceful window, and
escalates compelled children after it. These properties generate process trees
whose members independently honour or ignore ``SIGTERM``, including a child
adopted only after its parent is stopped, and assert the invariants a round
loop must keep:

- every signalled identifier was in the scan that preceded the signal;
- no child receives ``SIGKILL`` without an earlier ``SIGTERM``; and
- the loop settles every child the fake table can end, adopted children
  included.

Strategies: up to three parent identifiers, one adopted child per parent, a
graceful flag per process, a grace in ``[0, 2]`` seconds, and a forced-request
flag. The default Hypothesis example budget is used.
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


class _CheckedTree(_FakeTree):
    """A fake tree that checks each signal against its current scan.

    ``_FakeTree`` records the live set the loop scans. A signal for a child
    that is not in that set is recorded in ``outside``; a checked tree also
    adopts a configured child when its parent leaves the table, which exercises
    the loop's rescan.
    """

    def __init__(
        self,
        *,
        live: set[int],
        statuses: dict[int, int],
        graceful: dict[int, bool],
        adoptions: dict[int, int],
    ) -> None:
        """Build the tree and remember the adoptions it performs."""
        super().__init__(live=live, statuses=statuses, graceful=graceful)
        self.adoptions = adoptions
        self.outside: list[int] = []

    def kill(self, pid: int, number: int) -> None:
        """Check the target against the scan, then apply the signal."""
        if pid not in self.live:
            self.outside.append(pid)
        super().kill(pid, number)
        child = self.adoptions.get(pid)
        if child is not None and pid not in self.live:
            self.live.add(child)


@st.composite
def _trees(
    draw: st.DrawFn,
) -> tuple[frozenset[int], dict[int, bool], dict[int, int]]:
    """Draw a child table with one adopted child per parent."""
    parents = draw(st.sets(st.integers(min_value=1, max_value=16), max_size=3))
    adoptions = {parent: parent + 1_000 for parent in parents}
    pids = sorted(set(parents) | set(adoptions.values()))
    flags = draw(st.lists(st.booleans(), min_size=len(pids), max_size=len(pids)))
    return frozenset(pids), dict(zip(pids, flags, strict=True)), adoptions


def _assert_signals(tree: _CheckedTree, pids: frozenset[int]) -> None:
    """Assert signals name scanned children and escalate in order."""
    assert tree.outside == [], (
        f"cleanup signalled a process outside its current scan; got {tree.outside!r}"
    )
    signalled = {pid for pid, _ in tree.kills}
    assert signalled <= pids, (
        f"cleanup signalled a process outside the tree; got {signalled - pids!r}"
    )
    for pid in pids:
        signals = [number for target, number in tree.kills if target == pid]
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
    tree: tuple[frozenset[int], dict[int, bool], dict[int, int]],
    grace: float,
    force: bool,
) -> None:
    """Every generated tree, adoptions included, is settled within its scan."""
    pids, graceful, adoptions = tree
    fake = _CheckedTree(
        live=set(pids),
        statuses={},
        graceful=graceful,
        adoptions=adoptions,
    )
    cleanup = _run_cleanup(
        _Ledger(command_pid=-1),
        grace=grace,
        force=force,
        hooks=_hooks(fake, _Clock()),
    )

    _assert_signals(fake, pids)
    adopted = frozenset(adoptions.values())
    signalled = {pid for pid, _ in fake.kills}
    assert adopted <= signalled, (
        f"an adopted child was never signalled; got {adopted - signalled!r}"
    )
    assert not fake.live, f"the fake table still holds children: {fake.live!r}"
    assert cleanup.survivors == (), (
        f"a removable tree must settle without survivors; got {cleanup.survivors!r}"
    )
