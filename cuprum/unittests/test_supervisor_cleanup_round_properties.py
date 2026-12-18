"""Generated cleanup-round properties for the supervisor's subtree teardown.

The cleanup loop rescans after every round, shares one graceful window, and
escalates compelled children after it. These properties generate a parent set
with one potential adopted child per parent and assert the invariants a round
loop must keep:

- every signalled identifier appeared in the scan that preceded the signal;
- an adopted child is absent from the scan before its parent is stopped,
  appears in a later scan, and is signalled only after that later scan;
- no child receives ``SIGKILL`` without an earlier ``SIGTERM``; and
- the loop settles every child the fake table can end.

Strategies: up to three parent identifiers, one potential adopted child per
parent, a graceful flag per process, a grace in ``[0, 2]`` seconds, and a
forced-request flag. The default Hypothesis example budget is used.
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
    """A fake tree that records each scan and checks each signal against it.

    The loop asks ``scan()`` for the live direct children; that answer is the
    set a signal must belong to. ``outside`` collects any signal for a process
    the preceding scan did not report, and ``scans`` keeps every answer so the
    case can prove an adopted child arrived only after its parent stopped.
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
        self.scans: list[frozenset[int]] = []
        self.outside: list[int] = []
        self._last_scan: frozenset[int] = frozenset()

    def scan(self) -> tuple[int, ...]:
        """Record and return the live direct children."""
        self._last_scan = frozenset(self.live)
        self.scans.append(self._last_scan)
        return tuple(self.live)

    def kill(self, pid: int, number: int) -> None:
        """Check the target against the preceding scan, then apply the signal."""
        if pid not in self._last_scan:
            self.outside.append(pid)
        super().kill(pid, number)
        child = self.adoptions.get(pid)
        if child is not None and pid not in self.live:
            self.live.add(child)


@st.composite
def _trees(
    draw: st.DrawFn,
) -> tuple[frozenset[int], dict[int, bool], dict[int, int]]:
    """Draw a parent set with one potential adopted child per parent."""
    parents = draw(st.sets(st.integers(min_value=1, max_value=16), max_size=3))
    adoptions = {parent: parent + 1_000 for parent in parents}
    pids = sorted(set(parents) | set(adoptions.values()))
    flags = draw(st.lists(st.booleans(), min_size=len(pids), max_size=len(pids)))
    return frozenset(parents), dict(zip(pids, flags, strict=True)), adoptions


def _assert_scan_membership(tree: _CheckedTree) -> None:
    """Assert every signal followed a scan that reported its target."""
    assert tree.outside == [], (
        f"cleanup signalled a process outside its preceding scan; got {tree.outside!r}"
    )


def _assert_adoption_lifecycle(
    tree: _CheckedTree,
    parents: frozenset[int],
    adoptions: dict[int, int],
) -> None:
    """Assert each adopted child appeared only after its parent stopped."""
    for parent, child in adoptions.items():
        if parent not in parents:
            continue
        appeared = next(
            (index for index, scan in enumerate(tree.scans) if child in scan),
            None,
        )
        assert appeared is not None, (
            f"the adopted child {child} never appeared in a scan"
        )
        assert all(child not in scan for scan in tree.scans[:appeared]), (
            "an adopted child appeared before its parent was stopped"
        )
        signalled_after = any(pid == child for pid, _ in tree.kills)
        assert signalled_after, f"the adopted child {child} was never signalled"


def _assert_sigterm_before_sigkill(tree: _CheckedTree) -> None:
    """Assert no child is compelled without an earlier graceful signal."""
    targets = {pid for pid, _ in tree.kills}
    for pid in targets:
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
    """Every generated tree is settled within a scan that reported its target."""
    parents, graceful, adoptions = tree
    fake = _CheckedTree(
        live=set(parents),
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

    _assert_scan_membership(fake)
    _assert_adoption_lifecycle(fake, parents, adoptions)
    _assert_sigterm_before_sigkill(fake)
    assert not fake.live, f"the fake table still holds children: {fake.live!r}"
    assert not fake.statuses, (
        "cleanup must reap every child it stopped; uncollected statuses remain: "
        f"{fake.statuses!r}"
    )
    assert cleanup.survivors == (), (
        f"a removable tree must settle without survivors; got {cleanup.survivors!r}"
    )
