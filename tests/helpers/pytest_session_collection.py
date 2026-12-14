"""Count collected node IDs without letting the worker count into the total.

`pytest-xdist` gives every worker the whole session's collection, and the
controller receives one full ID list per worker. Summing those lists would
report every node once per worker, so a `-n 4` run would describe a suite four
times the size of the one that ran. This module keeps, per node, the count from
the single report that saw it most often: a genuine duplicate — one report that
really listed the same node twice — survives, while the copies that exist only
because several workers collected the same session collapse to one.

A *report* is one complete collection: the items of a serial session, or one
worker's finished collection. The tally is deliberately ignorant of which, so
both layouts are counted by the same rule and ADR-0030's comparison sees the
same multiplicity from either.
"""

from __future__ import annotations

import typing as typ
from collections import Counter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ("CollectionTally",)


class CollectionTally:
    """Per-node collection counts across one run's collection reports.

    Each report is folded in independently, and a node keeps the largest count
    any single report gave it. The maximum is the right rule rather than a sum
    because a worker's list is a view of the whole session, not a share of it:
    two workers reporting a node once each describe one node collected once,
    while one report listing a node twice describes a genuine duplicate.
    """

    def __init__(self) -> None:
        """Start an empty tally."""
        self._counts: dict[str, int] = {}

    def add(self, node_ids: cabc.Iterable[str]) -> None:
        """Fold one report's collected node IDs into the tally.

        Parameters
        ----------
        node_ids : Iterable of str
            One report's node IDs, in the order that report produced them.
        """
        for node, count in Counter(node_ids).items():
            if count > self._counts.get(node, 0):
                self._counts[node] = count

    @property
    def node_ids(self) -> tuple[str, ...]:
        """Every collected node ID once, sorted.

        Sorted order is what keeps a record comparable between runs: the order
        workers report in depends on which worker finished first.
        """
        return tuple(sorted(self._counts))

    @property
    def counts(self) -> dict[str, int]:
        """Each node's genuine count, sorted by node ID."""
        return dict(sorted(self._counts.items()))
