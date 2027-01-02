"""Publish bounded standard output without holding CPython's shutdown locks.

A daemon blocked inside BufferedWriter can make the interpreter abort when
it flushes standard streams at exit. Only bypass the exact built-in stack
on standard descriptors. Application adapters retain their own semantics.
"""

from __future__ import annotations

import io
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _write_standard(
    destination: object,
    value: str | bytes,
    admit: cabc.Callable[[], bool] | None = None,
) -> bool:
    """Return whether the raw stream handled this payload, including abandonment."""
    if type(destination) is not io.TextIOWrapper:
        return False
    buffer = destination.buffer
    if type(buffer) is not io.BufferedWriter:
        return False
    raw = buffer.raw
    if type(raw) is not io.FileIO or raw.fileno() not in {1, 2}:
        return False
    # Framing and heartbeat lines share the child byte stream. Avoid a
    # per-frame BOM or newline translation from a reconfigured text layer.
    data = (
        value.encode("utf-8", errors="backslashreplace")
        if isinstance(value, str)
        else value
    )
    _write_all(raw, data, admit)
    return True


def _write_all(
    raw: io.FileIO, data: bytes, admit: cabc.Callable[[], bool] | None
) -> None:
    """Recheck abandonment before retrying each short write."""
    pending = memoryview(data)
    while pending:
        if admit is not None and not admit():
            return
        written = raw.write(pending)
        if not written:
            msg = "standard stream made no write progress"
            raise BlockingIOError(msg)
        pending = pending[written:]
