"""Blocking-mode guard doubles for pump refusal and restoration tests."""

from __future__ import annotations


def fail_engage(**_kwargs: object) -> object:
    """Refuse to switch the descriptors to blocking mode."""
    msg = "blocking mode is unavailable for this descriptor pair"
    raise OSError(msg)


def fail_engage_with_value_error(**_kwargs: object) -> object:
    """Refuse the descriptors with ``ValueError`` rather than ``OSError``.

    Injected rather than provoked: on CPython ``os.set_blocking`` reports a bad
    descriptor as ``OSError``. The refusal is doubled anyway because
    ``_restore_stream_fd_blocking`` already suppresses ``ValueError``, so the
    module treats it as a possible outcome of the same call; the two halves of
    that lifecycle have to agree, or a ``ValueError`` would escape the decline
    seam and crash a hop the fallback could have carried.

    Raises
    ------
    ValueError
        Always, to model a blocking-mode refusal.
    """
    msg = "I/O operation on closed file"
    raise ValueError(msg)


class NoopGuard:
    """Blocking-mode guard double whose restore does nothing."""

    def restore(self) -> None:
        """Restore nothing; the descriptors here are placeholders."""


class RecordingGuard:
    """Blocking-mode guard double that records restoration ordering."""

    def __init__(self, events: list[str]) -> None:
        """Store the shared ordering log."""
        self.events = events

    def restore(self) -> None:
        """Record restoration after worker settlement."""
        self.events.append("restored")
