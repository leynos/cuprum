"""Release attached and unconnected wait4 pipes after attachment fails.

Transport closure removes selector ownership. Closing the retained Popen file
objects releases the descriptors before the failed spawn returns, even when a
surviving process still holds a writer and no EOF can arrive. An attached stdin
transport is aborted because an attachment failure owes no buffered writes.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc
    import subprocess


def release_failed_attachment_pipes(
    outputs: cabc.Iterable[asyncio.BaseTransport],
    stdin: asyncio.StreamWriter | None,
    popen: subprocess.Popen[bytes],
) -> tuple[Exception, ...]:
    """Attempt every release and return failures without masking spawn errors."""
    actions: list[cabc.Callable[[], None]] = [transport.close for transport in outputs]
    if stdin is not None:
        actions.append(stdin.transport.abort)
    actions.extend(
        pipe.close
        for pipe in (popen.stdin, popen.stdout, popen.stderr)
        if pipe is not None
    )
    failures: list[Exception] = []
    for action in actions:
        try:
            action()
        except (OSError, RuntimeError, ValueError) as error:
            failures.append(error)
    return tuple(failures)
