"""Compose startup validation and command supervision in an isolated process."""

from __future__ import annotations

import socket
import sys
import typing as typ

from cuprum import _supervisor_startup as startup
from cuprum import _supervisor_supervision as supervision
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_messages import _failure, _send

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the supervisor process, reporting each stage's outcome.

    Parameters
    ----------
    argv : collections.abc.Sequence[str] | None, optional
        Arguments the supervisor was invoked with; ``None`` uses
        ``sys.argv[1:]``.

    Returns
    -------
    int
        ``0`` once the command and its subtree have been dealt with, or a
        non-zero status if the supervisor itself could not start.
    """
    arguments = sys.argv[1:] if argv is None else list(argv)
    try:
        descriptor_fd = startup._parse_fd_argument(arguments, "descriptor-fd")
        control_fd = startup._parse_fd_argument(arguments, "control-fd")
    except ValueError as error:
        sys.stderr.write(f"cuprum supervisor: {error}\n")
        return 64
    control = socket.socket(fileno=above_standard(control_fd))
    try:
        try:
            request = startup._prepare_run(descriptor_fd)
        except startup._StartupError as failure:
            _send(control, _failure(failure.stage, failure.error))
            return 70
        message = supervision._run_supervised(control, request)
        _send(control, message)
        return 0 if message["type"] == "final" else 70
    finally:
        # Released on every path, so a caller that owns the descriptor — the
        # spawn handshake in a test, or the host in a real run — is not left
        # holding one the supervisor is done with.
        control.close()


__all__ = ["main"]
