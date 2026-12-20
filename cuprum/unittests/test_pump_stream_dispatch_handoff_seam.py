"""Tests for the test-owned closing-reader descriptor hand-off seam.

A closing reader transport normally declines native borrowing. The synthetic
descriptor seam alone may overrule that decline, because it supplies its own
descriptors and is never exposed to the transport-close hazard.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from cuprum import _pipeline_streams
from cuprum._pipeline_dispatch_hooks import _PumpStreamDispatchDependencies
from cuprum._pipeline_stream_fds import _pause_reader_transport, _ReaderPause
from cuprum.pump_events import RustPumpDeclineReason


class TestTestOwnedDescriptorHandoff:
    """A closing-reader decline yields only to the test-owned descriptor seam."""

    @staticmethod
    def _closing_pause() -> _ReaderPause:
        """Return the decline a closing reader transport produces."""
        return _ReaderPause(
            decline_reason=RustPumpDeclineReason.READER_PAUSE_FAILED,
            closing_transport=True,
        )

    def test_closing_pause_stays_declined_without_a_test_extractor(self) -> None:
        """A real hand-off keeps refusing a reader whose transport is closing."""
        dependencies = _PumpStreamDispatchDependencies()
        assert not dependencies.permit_closing_reader, (
            "production dispatch must not permit a closing reader"
        )
        closing = self._closing_pause()

        permitted = _pipeline_streams._permit_test_owned_descriptor_handoff(
            closing,
            permit_closing_reader=dependencies.permit_closing_reader,
        )

        assert permitted is closing, (
            "without a stubbed supply the decline must pass through untouched"
        )
        assert not permitted.may_hand_off, "a closing reader cannot lend its FD"
        assert permitted.decline_reason is RustPumpDeclineReason.READER_PAUSE_FAILED, (
            "the unstubbed decline must keep its pause-failure reason"
        )

    def test_closing_pause_is_permitted_for_a_test_owned_extractor(self) -> None:
        """The seam lends its own descriptors, so the closing veto cannot apply."""
        dependencies = _PumpStreamDispatchDependencies(
            raw_fd_extractor=lambda _s: 7,
            permit_closing_reader=True,
        )
        permitted = _pipeline_streams._permit_test_owned_descriptor_handoff(
            self._closing_pause(),
            permit_closing_reader=dependencies.permit_closing_reader,
        )

        assert permitted.may_hand_off, "a stubbed supply must permit the hand-off"
        assert permitted.decline_reason is None, (
            "a permitted hand-off must drop the decline reason"
        )
        assert permitted.resume is None, (
            "nothing was paused, so the permitted verdict carries no resume"
        )

    @pytest.mark.skipif(os.name == "nt", reason="Unix read-pipe close contract")
    def test_real_closing_transport_is_permitted_for_a_test_extractor(self) -> None:
        """The real pause producer, not just a hand-built one, reaches the seam.

        The cases above construct ``_ReaderPause`` themselves, so a change to
        the transport inspection that produces it would leave them green. This
        case closes an actual transport and gives its pause to the seam.
        """

        async def exercise() -> _ReaderPause:
            """Close a live read-pipe transport and take the pause it yields."""
            reader_fd, writer_fd = os.pipe()
            try:
                with os.fdopen(reader_fd, "rb", buffering=0) as read_pipe:
                    reader = asyncio.StreamReader()
                    protocol = asyncio.StreamReaderProtocol(reader)
                    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                        lambda: protocol, read_pipe
                    )
                    transport.close()
                    return _pause_reader_transport(reader)
            finally:
                os.close(writer_fd)

        pause = asyncio.run(exercise())

        assert pause.closing_transport, (
            "the real producer must mark the close the seam may overrule"
        )
        assert not pause.may_hand_off, "a closing transport must first decline"

        permitted = _pipeline_streams._permit_test_owned_descriptor_handoff(
            pause,
            permit_closing_reader=True,
        )

        assert permitted.may_hand_off, (
            "the stubbed descriptor supply must overrule the closing decline"
        )
        assert permitted.decline_reason is None, (
            "a permitted hand-off must drop the decline reason"
        )
