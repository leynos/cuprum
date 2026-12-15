"""The two settings every teardown route needs, carried as one value.

Terminating anything — one child or a whole pipeline — always needs the same
pair: how long to wait before escalating, and whether this run owns the
process group it is signalling. Those travelled as two separate arguments
through every teardown helper, which made each call site repeat the pairing
and pushed several signatures past the project's argument limit. Carrying them
as one value states the pairing once.

Per-stage ownership makes the pair genuinely one setting rather than two that
happen to travel together: a pipeline spawns each stage under the policy from
its own execution context, so ownership is a sequence indexed by stage while
the grace period is shared. ``owns_group`` therefore accepts either one flag
for a single process or one flag per process, and ``for_index`` resolves the
sequence form down to the single-process form the scalar helpers take.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum.sh import ExecutionContext


@dc.dataclass(frozen=True, slots=True)
class _OwnershipFacts:
    """The two ownership facts a teardown policy derives from a spawn."""

    owns_group: bool
    supervised: bool = False


def teardown_policy_for(
    ctx: ExecutionContext,
    *,
    ownership: _OwnershipFacts,
) -> _TeardownPolicy:
    """Return the teardown policy an execution context and its facts imply.

    Every route that tears a run down needs the same pairing: the run's
    ``cancel_grace`` and the ownership facts recorded at its spawn. Constructing
    the value here keeps those facts from drifting between the deadline,
    startup-abandon, and ordinary teardown sites.

    Returns
    -------
    _TeardownPolicy
        The policy those facts describe.
    """
    return _TeardownPolicy(
        ctx.cancel_grace,
        owns_group=ownership.owns_group,
        supervised=ownership.supervised,
    )


def teardown_policy_for_execution(
    execution: _SubprocessExecution,
) -> _TeardownPolicy:
    """Return the teardown policy this run's own recorded facts imply.

    The single-command teardown sites — the deadline's exit-expiry and the
    startup abandonment — both read the same two facts off the execution, so
    deriving them here keeps those sites from restating the pair.

    Returns
    -------
    _TeardownPolicy
        The policy this run's ``cancel_grace`` and ownership facts describe.
    """
    return teardown_policy_for(
        execution.ctx,
        ownership=_OwnershipFacts(
            owns_group=execution.owns_process_group,
            supervised=execution.supervises_descendants,
        ),
    )


@dc.dataclass(frozen=True, slots=True)
class _TeardownPolicy:
    """How long a teardown waits, and whose group it is allowed to signal.

    ``owns_group`` is either one flag covering every process, the
    single-command case, or one flag per process in the caller's own order, the
    pipeline case. A short or absent sequence leaves the remaining processes on
    the direct-child route rather than guessing an owner: an ownership
    bookkeeping slip degrades to signalling only the direct child, which is the
    behaviour every run had before ownership existed, instead of signalling a
    group this run never created.
    """

    grace_period: float
    # Keyword-only so a bare ``True``/``False`` can never be mistaken for the
    # grace period at a call site, and so the flag's meaning is stated where it
    # is set.
    owns_group: cabc.Sequence[bool] | bool = dc.field(default=False, kw_only=True)
    # Whether the process handle is a supervisor whose cleanup is requested
    # rather than signalled. Scalars rather than a sequence because the
    # supervised policy is refused on pipelines, which are the only multi-target
    # teardown route.
    supervised: bool = dc.field(default=False, kw_only=True)

    def owns_group_for(self, index: int) -> bool:
        """Return the ownership flag recorded for the process at ``index``."""
        if isinstance(self.owns_group, bool):
            return self.owns_group
        return index < len(self.owns_group) and self.owns_group[index]

    def ownership_of(self, count: int) -> tuple[bool, ...]:
        """Return one ownership flag per process, in the caller's own order.

        This is the sequence form of the same resolution :meth:`owns_group_for`
        performs one index at a time, for a caller that has to reason about
        every process at once — the fail-fast selection asks which stages own a
        group before it decides which to terminate.

        Returns
        -------
        tuple[bool, ...]
            ``count`` flags, each resolved as :meth:`owns_group_for` resolves
            it, so a short sequence is padded with the direct-child default.
        """
        return tuple(self.owns_group_for(index) for index in range(count))

    def for_index(self, index: int) -> _TeardownPolicy:
        """Return an equivalent policy resolved to the single process at ``index``."""
        return _TeardownPolicy(
            self.grace_period,
            owns_group=self.owns_group_for(index),
            supervised=self.supervised,
        )
