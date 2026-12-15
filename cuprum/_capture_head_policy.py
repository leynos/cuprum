"""The capture policy that keeps the head of a stream instead of its tail.

:class:`~cuprum.capture_policy.BoundedCapture` retains the most recent bytes of
a stream, which suits a caller that wants to know how a child *ended*. Some
callers need the opposite end: a version banner, a first-error line, or the
opening of a document is decided by the first bytes a child writes, and a bound
that keeps the tail throws exactly those away. Before this module existed such a
caller had two bad options — capture the whole stream and slice the head
afterwards, which defeats the memory bound; or capture nothing and run the child
again with a head-reading filter that changes what is executed.

:class:`HeadBoundedCapture` is the third option, and it is symmetric with the
tail policy in everything a caller reasons about: a positive byte budget, an
exact drop count on the finalized record, and a bound on the parent's retention
that holds however much the child writes. The one asymmetry is the end that
survives, and one asymmetry of *consequence* follows from it: a head begins at
the stream's first byte and can only ever be cut at its trailing edge, so it
needs none of the encoding restriction the tail policy carries. See
:mod:`cuprum._bounded_encoding` for the tail policy's restriction and
:func:`cuprum._capture_decode._trim_head_to_code_point` for why the head does
not need one.

This module is a leaf so that :mod:`cuprum.capture_policy` stays within the
project's module-size ceiling while still naming the type. That module
re-exports the class and includes it in the ``CapturePolicy`` union; the class
itself lives here, and the bound rule it shares with the tail policy lives in
:mod:`cuprum._capture_bound`.
"""

from __future__ import annotations

import dataclasses as dc

from cuprum._capture_bound import _is_positive_int

__all__ = ["HeadBoundedCapture"]


@dc.dataclass(frozen=True, slots=True)
class HeadBoundedCapture:
    """Retain only the first ``max_bytes`` of the stream.

    New bytes past the bound are still read — the child is never blocked — but
    they are discarded rather than kept, so the parent's memory is bounded by
    ``max_bytes`` however much the child writes. The retained head is a prefix
    of the child's output, trimmed at its trailing edge to a code-point
    boundary before decoding, and the drop count is reported exactly on the
    finalized :class:`~cuprum.capture_policy.CapturedStream`.

    The bound is on bytes, not characters: a caller bounding at 4096 gets at
    most 4096 bytes of text. This is the same rule, and the same reasoning, as
    :class:`~cuprum.capture_policy.BoundedCapture`; the two policies differ only
    in which end of the stream survives.

    Unlike the tail policy, a head-bounded *text* capture admits nearly every
    encoding. A tail can begin inside a code point, so decoding it needs to find
    a boundary the bound has already discarded; a head always begins at the
    stream's first byte and is only ever cut at its end, where a strict final
    decode of the retained prefix mends the seam. A multi-byte East Asian codec,
    refused for a tail capture, is therefore admissible here. The exception is a
    codec whose decoding is not prefix-monotonic — IDNA and punycode decode a
    whole label, and the unicode-escape family gives a backslash sequence a
    meaning that changes when it is cut — so a byte-truncated head under them is
    not the beginning of the stream's text. A head-bounded text capture refuses
    that handful before spawning.

    Parameters
    ----------
    max_bytes : int
        Positive byte budget for the retained head. Must be strictly positive.
        A ``bool`` is rejected too, so ``True`` cannot arrive as a one-byte
        budget the caller never named.

    Examples
    --------
    >>> HeadBoundedCapture(max_bytes=8).max_bytes
    8
    >>> HeadBoundedCapture(max_bytes=1024)
    HeadBoundedCapture(max_bytes=1024)
    """

    max_bytes: int

    def __post_init__(self) -> None:
        """Reject a bound that cannot retain anything.

        Raises
        ------
        ValueError
            If ``max_bytes`` is not a positive integer.
        """
        if not _is_positive_int(self.max_bytes):
            msg = (
                "HeadBoundedCapture max_bytes must be a positive integer, "
                f"got {self.max_bytes!r}"
            )
            raise ValueError(msg)
