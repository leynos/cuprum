"""Which consumer owns a live byte reader right now.

A ``ByteStreamReader`` supports exactly one consumer. Two consumers on one
reader do not fail: they split the chunk stream between them, and each sees a
plausible-looking subsequence of the child's output. That is the worst kind of
bug to diagnose from a protocol mismatch, so the reader keeps a small claim
instead.

The claim is held for a manual read only while that read is actually waiting on
the queue. A drain, by contrast, holds it for its whole run. That asymmetry is
deliberate: a drain is a bounded operation the caller asked for, whereas a
manual ``async for`` loop is indistinguishable from one the caller has simply
stopped pulling, and holding a claim across such a loop would refuse the
supported "read a prefix by hand, then drain the rest" pattern.

So the claim refuses genuine overlap — a manual read racing a drain, two
overlapping drains, or a second manual read started before the first one's queue
await has returned — and nothing else. It cannot see an idle manual iterator,
which is why the users' guide states the handoff rule rather than pretending the
reader can identify every historical owner.
"""

from __future__ import annotations

import enum
import typing as typ

from cuprum._process_handle_errors import StreamClaimedError

if typ.TYPE_CHECKING:
    from cuprum._byte_stream.reader import ByteStreamReader

__all__ = [
    "_StreamClaim",
    "_claim_for_drain",
    "_release_drain_claims",
    "_release_manual_claim",
    "_take_manual_claim",
]


class _StreamClaim(enum.StrEnum):
    """Which kind of consumer currently owns a reader.

    ``FREE`` is the ordinary state. ``MANUAL`` is held across one manual
    ``__anext__`` await. ``DRAIN`` is held for the whole of one ``drain()``
    call, so a manual read cannot slip between that helper's chunks.
    """

    FREE = "free"
    MANUAL = "manual"
    DRAIN = "drain"


def _take_manual_claim(reader: ByteStreamReader) -> None:
    """Claim *reader* for one manual read, or refuse.

    Called from ``ByteStreamReader.__anext__`` immediately before it awaits the
    queue. A reader the helper already owns, or one another manual read is
    already awaiting on, is refused rather than silently shared.

    Parameters
    ----------
    reader : ByteStreamReader
        The reader about to be read by hand.

    Raises
    ------
    StreamClaimedError
        If the reader is already claimed by a drain or by another read.
    """
    claim = reader._claim
    if claim is _StreamClaim.FREE:
        reader._claim = _StreamClaim.MANUAL
        return
    raise StreamClaimedError(reader.stream, owner=_owner_of(claim))


def _owner_of(claim: _StreamClaim) -> str:
    """Describe who holds *claim*, for the refusal message.

    The description is derived from the conflicting claim rather than fixed by
    the refusing call site, so a manual-versus-manual conflict does not blame
    the drain helper and a drain-versus-drain conflict does not claim "another
    consumer" when it is really another drain.

    Parameters
    ----------
    claim : _StreamClaim
        The claim already held, which is never ``FREE`` at a refusal.

    Returns
    -------
    str
        ``"the drain helper"`` or ``"another consumer"``.
    """
    return "the drain helper" if claim is _StreamClaim.DRAIN else "another consumer"


def _release_manual_claim(reader: ByteStreamReader) -> None:
    """Return a manually claimed reader to ``FREE``.

    Only a manual claim is released here, so a drain that somehow observes a
    late manual release cannot lose its own claim.
    """
    if reader._claim is _StreamClaim.MANUAL:
        reader._claim = _StreamClaim.FREE


def _claim_for_drain(readers: tuple[ByteStreamReader, ...]) -> None:
    """Claim both readers for one drain, or claim neither.

    Every reader is checked before any is mutated, so a refusal on the second
    reader leaves the first unclaimed. Both loops run in one synchronous turn,
    which is what makes the acquisition indivisible on the event loop: no other
    task can observe one reader claimed and the other still free.

    Parameters
    ----------
    readers : tuple[ByteStreamReader, ...]
        The stdout and stderr readers a drain is about to consume.

    Raises
    ------
    StreamClaimedError
        If any reader is already claimed. The error names the first
        conflicting stream, stdout first.
    """
    conflict = next(
        (reader for reader in readers if reader._claim is not _StreamClaim.FREE),
        None,
    )
    if conflict is not None:
        raise StreamClaimedError(conflict.stream, owner=_owner_of(conflict._claim))
    for reader in readers:
        reader._claim = _StreamClaim.DRAIN


def _release_drain_claims(readers: tuple[ByteStreamReader, ...]) -> None:
    """Release a drain's claims, once, after both its tasks have stopped.

    Only a drain claim is cleared: a reader the caller closed or another state
    reached during the drain keeps its own record.
    """
    for reader in readers:
        if reader._claim is _StreamClaim.DRAIN:
            reader._claim = _StreamClaim.FREE
