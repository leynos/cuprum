"""Constants and errors shared by the supervised process and its teardown.

The wrapper and the teardown module both use these values; a separate leaf
keeps them from importing each other.

Only the standard library is used.
"""

from __future__ import annotations


class _SupervisedStatusMissingError(RuntimeError):
    """The supervisor ended without recording the command's exit status."""


# What the host allows a supervisor to spend cleaning up beyond the run's own
# graceful window. It covers the supervisor's shared SIGTERM grace plus its
# one-second forced-settlement bound and scheduling overhead.
_SUPERVISED_CLEANUP_ALLOWANCE_S = 2.0
# The last-resort wait after SIGKILLing the supervisor itself.
_FORCED_EXIT_WAIT_S = 1.0
