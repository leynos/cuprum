"""Bounded failure diagnostics at the public live byte drain boundary.

Callbacks can raise public Cuprum errors themselves, so their messages and
metadata remain untrusted. Logging must preserve both failure identity and
reader cleanup even when an installed handler raises.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

import pytest

from cuprum import (
    ConsumerCancelledError,
    EchoStream,
    LiveStreamError,
    StreamClaimedError,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    from cuprum import ByteChunk
    from cuprum._stream_consumer_errors import ConsumerStreamName

_PRIVATE_PAYLOAD = "caller-private-payload"
_LOGGER = logging.getLogger("cuprum.stream")


def _drain_warning(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    """Require one drain warning from the stream logger."""
    records = [
        record
        for record in caplog.records
        if record.name == "cuprum.stream"
        and record.getMessage().startswith("live_byte_drain_failed")
    ]
    assert len(records) == 1, "one failed drain must emit exactly one warning"
    return records[0]


def _failure(kind: str, *, untrusted: bool) -> Exception:
    """Build a typed error carrying caller-owned message and optional metadata."""
    stream = _PRIVATE_PAYLOAD if untrusted else "stdout"
    if kind == "ConsumerCancelledError":
        error: Exception = ConsumerCancelledError(
            typ.cast("ConsumerStreamName", stream)
        )
    elif kind == "StreamClaimedError":
        error = StreamClaimedError(
            EchoStream.STDOUT,
            owner=_PRIVATE_PAYLOAD if untrusted else "another consumer",
        )
    else:
        error = LiveStreamError(EchoStream.STDOUT)
    if untrusted and isinstance(error, (LiveStreamError, StreamClaimedError)):
        error.stream = typ.cast("EchoStream", stream)
    error.args = (_PRIVATE_PAYLOAD,)
    error.__cause__ = ValueError(_PRIVATE_PAYLOAD)
    return error


async def _raise_from_callback(error: Exception) -> str:
    """Raise the supplied failure through a real handle and return its run id."""
    cause = error.__cause__
    handle = await _PYTHON(
        "-c", f"import sys; sys.stdout.write({_PRIVATE_PAYLOAD!r})"
    ).start_bytes()
    async with handle:

        async def fail(_chunk: ByteChunk) -> None:
            """Expose the supplied callback failure unchanged."""
            await asyncio.sleep(0)
            raise error

        with pytest.raises(type(error)) as raised:
            await handle.drain(stdout=fail)
        assert raised.value is error, (
            "logging must preserve the original error instance"
        )
        assert raised.value.__cause__ is cause, "logging must preserve its cause"
        await handle.drain()
        await handle.wait()
        return str(handle._run.execution.observation.exec_id)


@pytest.mark.parametrize(
    "kind", ["LiveStreamError", "ConsumerCancelledError", "StreamClaimedError"]
)
@pytest.mark.parametrize("untrusted", [False, True])
def test_drain_reports_only_bounded_failure_metadata(
    caplog: pytest.LogCaptureFixture, kind: str, *, untrusted: bool
) -> None:
    """Every typed error yields one correlated record with bounded labels."""
    with caplog.at_level(logging.WARNING, logger="cuprum.stream"):
        exec_id = asyncio.run(_raise_from_callback(_failure(kind, untrusted=untrusted)))
    record = _drain_warning(caplog)
    fields = record.__dict__
    assert fields["cuprum_exec_id"] == exec_id, (
        "the warning must identify its execution"
    )
    assert fields["cuprum_stream"] == ("unknown" if untrusted else "stdout"), (
        "stream labels must be bounded"
    )
    assert fields["cuprum_error_type"] == kind, (
        "the warning must identify its public error category"
    )
    if kind == "StreamClaimedError":
        assert fields["cuprum_owner"] == (
            "unknown" if untrusted else "another consumer"
        ), "owner labels must be bounded"
    assert _PRIVATE_PAYLOAD not in caplog.text, (
        "payloads, error messages and causes must stay private"
    )
    assert _PRIVATE_PAYLOAD not in repr(fields), (
        "structured fields must exclude caller-owned metadata"
    )


class _RaisingHandler(logging.Handler):
    """A caller-owned handler that refuses every record."""

    def __init__(self, error: BaseException) -> None:
        """Remember the failure to raise from emit."""
        super().__init__()
        self.error = error
        self.attempts = 0

    def emit(self, record: logging.LogRecord) -> None:
        """Fail when the warning reaches this handler."""
        if record.name != "cuprum.stream" or not record.getMessage().startswith(
            "live_byte_drain_failed"
        ):
            return
        self.attempts += 1
        raise self.error


@pytest.mark.parametrize(
    "handler_error",
    [RuntimeError, asyncio.CancelledError, SystemExit, KeyboardInterrupt],
)
@pytest.mark.parametrize(
    "kind", ["LiveStreamError", "ConsumerCancelledError", "StreamClaimedError"]
)
def test_raising_log_handlers_preserve_the_drain_failure(
    caplog: pytest.LogCaptureFixture, kind: str, handler_error: type[BaseException]
) -> None:
    """Even process-level exceptions from a handler preserve the drain error."""
    handler = _RaisingHandler(handler_error("logger failed"))
    _LOGGER.addHandler(handler)
    try:
        with caplog.at_level(logging.WARNING, logger="cuprum.stream"):
            asyncio.run(_raise_from_callback(_failure(kind, untrusted=False)))
        assert handler.attempts == 1, (
            "the drain warning must reach the raising handler once"
        )
    finally:
        _LOGGER.removeHandler(handler)
        handler.close()


class _CallerPrivateError(LiveStreamError):
    """An application exception name that must not become a metric label."""


def test_callback_subclasses_use_the_fixed_public_error_category(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Caller-defined exception names cannot enlarge the diagnostic vocabulary."""
    with caplog.at_level(logging.WARNING, logger="cuprum.stream"):
        asyncio.run(_raise_from_callback(_CallerPrivateError(EchoStream.STDOUT)))
    record = _drain_warning(caplog)
    assert record.__dict__["cuprum_error_type"] == "LiveStreamError", (
        "application subclass names must be projected to their public category"
    )


def test_a_real_overlapping_drain_reports_its_owner(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An acquisition refusal reports the known claim owner without splitting bytes."""

    async def scenario() -> None:
        """Hold one callback while the second public drain is refused."""
        entered = asyncio.Event()
        released = asyncio.Event()

        async def hold(_chunk: ByteChunk) -> None:
            """Retain ownership until the refusal has been observed."""
            entered.set()
            await released.wait()

        handle = await _PYTHON("-c", "print('ready')").start_bytes()
        async with handle:
            running = asyncio.create_task(handle.drain(stdout=hold))
            try:
                await asyncio.wait_for(entered.wait(), 30)
                with pytest.raises(StreamClaimedError):
                    await asyncio.wait_for(handle.drain(), 30)
            finally:
                released.set()
                await asyncio.wait_for(running, 30)
            await handle.wait()

    with caplog.at_level(logging.WARNING, logger="cuprum.stream"):
        asyncio.run(scenario())
    record = _drain_warning(caplog)
    assert record.__dict__["cuprum_owner"] == "the drain helper", (
        "an overlap must name the actual drain owner"
    )
