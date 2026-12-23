"""Pipe failures release the other supervised stream reader."""

from __future__ import annotations

import asyncio
import typing as typ
from unittest import mock

import pytest

from cuprum._supervisor_pipes import _communicate_pipes


def test_a_failed_reader_joins_its_pending_sibling() -> None:
    """The primary read error propagates after the pending reader unwinds."""

    async def drive() -> None:
        """Coordinate reader startup and observe the cancellation finalizer."""
        started = asyncio.Event()
        released = asyncio.Event()

        async def fail() -> bytes:
            """Fail once the sibling is blocked in its read."""
            await started.wait()
            message = "read failed"
            raise OSError(message)

        async def pending() -> bytes:
            """Record when cancellation releases the sibling."""
            started.set()
            try:
                await asyncio.Future()
            finally:
                released.set()
            return b""

        stdout = mock.Mock(read=mock.AsyncMock(side_effect=fail))
        stderr = mock.Mock(read=mock.AsyncMock(side_effect=pending))
        with pytest.raises(OSError, match="read failed"):
            await _communicate_pipes(
                None,
                typ.cast("asyncio.StreamReader", stdout),
                typ.cast("asyncio.StreamReader", stderr),
                None,
            )
        assert released.is_set(), (
            "the pending reader must finish before the error returns"
        )

    asyncio.run(drive())
