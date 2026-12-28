"""Best-effort release of retained and attached wait4 pipe resources."""

from __future__ import annotations

import asyncio
import io
from unittest import mock

from cuprum._wait4_process_pipe_release import release_failed_attachment_pipes


def test_failed_attachment_releases_every_pipe_after_a_transport_error() -> None:
    """An output close failure must not skip the writer abort or raw files."""
    failure = OSError("read transport close failed")
    first = mock.Mock(spec=asyncio.BaseTransport)
    first.close.side_effect = failure
    second = mock.Mock(spec=asyncio.BaseTransport)
    writer = mock.Mock(spec=asyncio.StreamWriter)
    popen = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO())
    failures = release_failed_attachment_pipes((first, second), writer, popen)
    assert failures == (failure,), (
        f"release failures must remain observable: {failures!r}"
    )
    second.close.assert_called_once_with()
    writer.transport.abort.assert_called_once_with()
    assert all(pipe.closed for pipe in (popen.stdin, popen.stdout, popen.stderr)), (
        "all retained files must close despite a transport failure"
    )
