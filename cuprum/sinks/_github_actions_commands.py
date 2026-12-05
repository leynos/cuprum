"""Workflow-command escaping, framing, and lease tokens for Actions sinks.

The runner parses these values as a wire format: data and property positions
have different escape rules, and the stop-commands token must be unguessable.
They live apart from the session that writes them so the wire vocabulary and
the framing lifecycle remain separate concerns. The frame writer and the
failure-annotation builder are here because both construct that wire format;
the session decides when a block may be published.
"""

from __future__ import annotations

import secrets
import typing as typ

from cuprum.sinks.base import TerminalOutcome

if typ.TYPE_CHECKING:
    from cuprum.sinks.base import SessionOutcome

_STOP_TOKEN_LENGTH = 16
_ERROR_PREFIX = "::error "


def _escape_data(value: str) -> str:
    """Escape a value used in a workflow-command data position.

    GitHub Actions replaces ``%25``, ``%0D``, and ``%0A`` in the *data*
    segment after ``::command::``; see the workflow-command reference. The
    escaping here mirrors that contract.

    Returns
    -------
    str
        The escaped value safe for a workflow-command data position.
    """
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    """Escape a value used in a workflow-command property position.

    Property values (for example ``title=``) additionally escape ``:`` and
    ``,``, which delimit the property list.

    Returns
    -------
    str
        The escaped value safe for a workflow-command property position.
    """
    return _escape_data(value).replace(":", "%3A").replace(",", "%2C")


def _new_stop_token() -> str:
    """Return a fresh stop-commands token.

    The token must be unpredictable to the child whose output the lease
    shields: a guessable token would let hostile child output end the lease
    early and resume workflow-command processing. ``secrets.token_hex`` draws
    from the operating system's CSPRNG.

    Returns
    -------
    str
        A fresh unpredictable hexadecimal token.
    """
    return secrets.token_hex(_STOP_TOKEN_LENGTH // 2)


def _write_frame_block(log: typ.IO[str], frames: tuple[str, ...]) -> None:
    """Write one complete framing block to *log* and flush it.

    Echo writes a binary-capable destination through ``log.buffer`` and flushes
    that buffer immediately, bypassing the text layer. A buffered text
    destination therefore has to be flushed when a framing block is complete,
    or the runner can read child bytes before the workflow command that was
    meant to precede them. One flush per block publishes the block at the
    flush that ends it, without changing child echo. A failed flush leaves the
    bytes already written in the destination.
    """
    if not frames:
        return
    for frame in frames:
        log.write(frame)
    log.flush()


def _error_annotation(label: str, outcome: SessionOutcome) -> str:
    """Build the one ``::error::`` frame for a failed run.

    The title is the escaped annotation label; the message is the categorical
    detail or outcome value, never exception text or argv.

    Returns
    -------
    str
        The escaped workflow-command frame for the failed run.
    """
    title = _escape_property(label)
    detail = outcome.detail or outcome.outcome.value
    return f"{_ERROR_PREFIX}title={title}::{_escape_data(detail)}\n"


def _failure_annotation(
    label: str,
    outcome: SessionOutcome,
    *,
    emit: bool,
) -> tuple[str, ...] | None:
    """Build the failed run's annotation block, or ``None`` when none is due."""
    if not emit or outcome.outcome == TerminalOutcome.EXIT_ZERO:
        return None
    return (_error_annotation(label, outcome),)


__all__ = [
    "_error_annotation",
    "_escape_data",
    "_escape_property",
    "_failure_annotation",
    "_new_stop_token",
    "_write_frame_block",
]
