"""Read and decode one record from a supervisor control channel.

This unit owns channel I/O and protocol decoding. ``_SupervisorRecord`` owns
state publication and cleanup decisions, so callers can inspect a channel read
before publishing its result on the command handle.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._supervisor_diagnostics import _log_supervisor_failed
from cuprum._supervisor_protocol import (
    _Exited,
    _Failure,
    _Final,
    _ProtocolError,
    _Started,
    decode_record,
)

if typ.TYPE_CHECKING:
    from cuprum._supervisor_channel import _AsyncFrameReader

# One decoded record, or ``None`` at end of stream or after a decode failure.
type _Record = _Exited | _Failure | _Final | _Started | None


@dc.dataclass(frozen=True, slots=True)
class _RecordRead:
    """One decoded message and any channel or protocol error it produced."""

    record: _Record
    error: BaseException | None


class _SupervisorRecordReader:
    """Read one decoded record without publishing command or cleanup state."""

    def __init__(self, *, pid: int, reader: _AsyncFrameReader) -> None:
        """Keep the command identity and the channel reader together."""
        self._pid = pid
        self._reader = reader

    async def read_next(self) -> _RecordRead:
        """Read and decode one channel message without changing its owner.

        Returns
        -------
        _RecordRead
            The decoded record and a channel or decode error, if one occurred.
        """
        try:
            message = await self._reader.next_message()
        except (OSError, _ProtocolError) as error:
            return _RecordRead(record=None, error=error)
        if message is None:
            return _RecordRead(record=None, error=None)
        try:
            record = decode_record(message)
        except _ProtocolError as error:
            return _RecordRead(record=None, error=error)
        if isinstance(record, _Failure):
            _log_supervisor_failed(
                self._pid,
                stage=record.stage,
                errno=record.errno,
                message=record.diagnostic,
            )
        return _RecordRead(record=record, error=None)


__all__ = ["_Record", "_RecordRead", "_SupervisorRecordReader"]
