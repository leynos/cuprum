"""Best-effort release of an upstream reader whose drain timed out.

A bounded post-close drain that times out or is cancelled leaves the reader
attached to a pipe nobody will read again. This module owns only the
transport-release step and its terminal diagnostics: it attempts to close the
reader transport, normally handing the producer a broken pipe so its write
fails and the stage exits, and records which of the three terminal results
occurred. The drain and settle policy lives in
:mod:`cuprum._streams_pump_settle`; the timeout is supplied by the caller so
the policy and this release step stay separable.

The release is best-effort: a transport that is absent or refuses to close may
leave the producer unreleased, an already-closing transport may complete the
closure itself, and a producer that handles the broken pipe without exiting
keeps running. Use a configured pipeline timeout when completion must be
bounded whatever the producer does.
"""

from __future__ import annotations

import logging
import typing as typ

from cuprum._stream_transport import _stream_transport
from cuprum.pump_observation import _current_pump_event_exec_id

if typ.TYPE_CHECKING:
    import asyncio

# The release is part of the pump's contract, not a separate subsystem, so its
# records stay on the pump's logger. An operator filtering `cuprum._streams_pump`
# sees the whole transfer lifecycle — write, close, and release — in one place.
_LOGGER = logging.getLogger("cuprum._streams_pump")

_READER_RELEASE_EVENT = "stream_reader_release_suppressed"
_READER_RELEASED_EVENT = "stream_reader_released"
_READER_RELEASE_SKIPPED_EVENT = "stream_reader_release_skipped"


def _release_stream_reader_transport(
    reader: asyncio.StreamReader,
    *,
    discarded_bytes: int | None = None,
    timeout_s: float,
) -> None:
    """Close an upstream reader whose bounded drain timed out or was cancelled.

    The drain's timeout or cancellation means the pump is finished with this
    reader, but the reader is still attached to an open pipe. Left open, a
    producer that keeps writing fills the pipe buffer and blocks with no
    timeout, and pipeline completion waits for that stage forever. Closing the
    transport is what the loop would have done at EOF, and it normally makes
    the producer's next write fail with a broken pipe so the stage exits and
    the pipeline settles. The release is best-effort: a close that is skipped
    or fails, or a producer that handles the broken pipe without exiting, may
    leave the stage running, so a run that must settle whatever the producer
    does needs its own pipeline timeout. When the stage does exit on the
    broken pipe, that exit is an ordinary pipeline failure, so the fail-fast
    rule may then terminate other still-running stages, including a downstream
    stage that had stopped reading but had not yet finished.

    Nothing is released unless the transport is present and still open, so a
    reader without a transport — a test double, or an already-closed pipe —
    completes without error and repeated calls are safe. The reader itself is
    not reused afterwards; closing it discards any bytes still unread.

    All three terminal results are reported at ``WARNING``. A forced close is
    the cause of a failure an operator would otherwise see only as a
    broken-pipe pipeline stage, so it must be diagnosable without raising the
    log level; a skipped or failed close is the case where the intended release
    did not happen at all, and is equally worth seeing. The failure mode is
    routine and recoverable, so this is not an error, and the fields are
    bounded — no payload, path, or descriptor number.

    Parameters
    ----------
    reader : asyncio.StreamReader
        The upstream reader the pump has finished draining.
    discarded_bytes : int | None
        Bytes the bounded window discarded before giving up, when known.
    timeout_s : float
        The post-close window that expired before this release was attempted.
    """
    context: dict[str, object] = {
        "cuprum_operation": "close",
        "cuprum_timeout_s": timeout_s,
        "cuprum_discarded_bytes": discarded_bytes,
        "cuprum_exec_id": _current_pump_event_exec_id(),
    }
    _attempt_reader_close(reader, context)


def _attempt_reader_close(
    reader: asyncio.StreamReader,
    context: dict[str, object],
) -> None:
    """Close the reader's transport, reporting which terminal result occurred.

    A transport that is absent or already closing is reported as a skipped
    release rather than treated as success, because in both cases nothing was
    released and a still-writing producer keeps its pipe.
    """
    transport = _stream_transport(reader)
    close = getattr(transport, "close", None)
    if not callable(close):
        _log_release_skipped("no_transport", context)
        return
    is_closing = getattr(transport, "is_closing", None)
    if callable(is_closing) and is_closing():
        _log_release_skipped("already_closing", context)
        return
    try:
        close()
    except (RuntimeError, OSError) as exc:
        _LOGGER.warning(
            "%s operation=close reason=close_failed error=%s",
            _READER_RELEASE_EVENT,
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
            extra={
                **context,
                "cuprum_reason": "close_failed",
                "cuprum_error_type": type(exc).__name__,
            },
        )
        return
    _LOGGER.warning(
        "%s operation=close timeout_s=%s discarded_bytes=%s",
        _READER_RELEASED_EVENT,
        context["cuprum_timeout_s"],
        context["cuprum_discarded_bytes"],
        extra=context,
    )


def _log_release_skipped(reason: str, context: dict[str, object]) -> None:
    """Report a release that could not close an open transport."""
    _LOGGER.warning(
        "%s operation=close reason=%s",
        _READER_RELEASE_SKIPPED_EVENT,
        reason,
        extra={**context, "cuprum_reason": reason},
    )


__all__ = [
    "_release_stream_reader_transport",
]
