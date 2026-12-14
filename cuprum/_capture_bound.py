"""The positive byte-bound rule the capture policies share.

Every capture policy that bounds retention takes a positive integer byte count,
and all of them must reject the same two impostors: a value that is not an
integer at all, and a ``bool``. Python makes ``True`` an ``int`` subclass, so
``max_bytes=True`` would otherwise arrive as a documented-looking one-byte
budget the caller never named.

The rule lives here rather than in :mod:`cuprum.capture_policy` because two
policy modules need it and only one of them can define it. ``capture_policy``
is at the project's module-size ceiling, so :class:`~cuprum.capture_policy.
HeadBoundedCapture` is defined in its own leaf; a rule stated in either module
would force the other to import it and make the pair a cycle. This is the same
extraction :mod:`cuprum.capture_presence` records for the "is anything
captured?" predicate, and for the same reason.

The rule is deliberately distinct from
:func:`cuprum._byte_bound._validate_positive_byte_bound`, which raises
``TypeError`` for a non-integer. A capture policy has always answered a bad
bound with ``ValueError`` naming the policy, and that is the contract callers
already handle; changing it to share the newer helper would be a silent
breaking change dressed as a de-duplication.
"""

from __future__ import annotations

__all__ = ["_is_positive_int"]


def _is_positive_int(value: object) -> bool:
    """Whether *value* is a positive integer rather than a ``bool``.

    ``bool`` is an ``int`` subclass, so ``True`` would otherwise pass as a
    one-byte budget for something the caller never documented as a number.
    ``RunOutputOptions.max_echo_line_bytes`` draws the same line for the same
    reason.

    Returns
    -------
    bool
        Whether *value* is an ``int``, is not a ``bool``, and is positive.

    Examples
    --------
    >>> _is_positive_int(8)
    True
    >>> _is_positive_int(True)
    False
    >>> _is_positive_int(0)
    False
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
