"""The bounded windows a run's cleanup waits inside.

These figures are shared by modules that cannot import one another: the drain
that settles readers, the post-exit path that bounds a survivor-held pipe, and
the deadline that re-decides a window mid-wait. Keeping them in a leaf module
with no ``cuprum`` imports is what lets each of those read one definition
without the importers forming a cycle, and it means a change to a window moves
every route that honours it rather than only the one that was edited.
"""

from __future__ import annotations

# A run with no configured timeout is unbounded, so settled cleanup bounds its
# wait for a survivor-held pipe; the window keeps a stuck pipe from hanging it.
# It also bounds a drain's wait for readers that suppress cancellation, because
# a reader that refuses to stop would otherwise hold the caller for ever.
_INCOMPLETE_CLEANUP_DRAIN_S = 2.0

# Readers get half of that window, and the settlement that owns the window
# spends the rest. The split matters: the outer allowance must outlast the
# gather it wraps, or the wrapper expires at the same instant the gather would
# have reported its own abandonment, and which of the two an operator sees
# depends on scheduling.
_READER_SETTLE_S = _INCOMPLETE_CLEANUP_DRAIN_S / 2


__all__ = [
    "_INCOMPLETE_CLEANUP_DRAIN_S",
    "_READER_SETTLE_S",
]
