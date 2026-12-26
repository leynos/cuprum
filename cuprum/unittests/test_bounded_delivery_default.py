"""Public omission, customization and explicit inline delivery contracts."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import io
import threading
import typing as typ
from unittest import mock

import pytest

from cuprum._bounded_delivery import _DeliveryPayload, _DeliveryWorker
from cuprum.echo_events import EchoErrorCategory, EchoStream
from cuprum.sh import (
    BoundedDelivery,
    ExecutionContext,
    PipelineResult,
    RunOutputOptions,
    TimeoutExpired,
)
from tests.helpers.catalogue import python_builder

if typ.TYPE_CHECKING:
    import pathlib


def _patient_delivery() -> BoundedDelivery:
    """Give callback assertions enough time on a contended test host."""
    policy = RunOutputOptions().delivery
    assert isinstance(policy, BoundedDelivery), "the default must be bounded"
    return dc.replace(policy, drain_grace_s=5.0)


class _RejectingSink(io.StringIO):
    """Expose the callback thread and fail at the first write."""

    def __init__(self) -> None:
        """Start without observations."""
        super().__init__()
        self.owner: threading.Thread | None = None

    def write(self, text: str, /) -> int:
        """Identify the calling thread even when the error is deferred."""
        self.owner = threading.current_thread()
        raise BrokenPipeError


@pytest.mark.parametrize("pipeline", [False, True])
@pytest.mark.parametrize("inline", [False, True])
def test_callback_owner_and_error_contract(*, pipeline: bool, inline: bool) -> None:
    """Check thread affinity, capture and immediate versus deferred errors."""
    command = python_builder()("-c", "print('output')")
    subject = command | command if pipeline else command
    sink = _RejectingSink()
    context = ExecutionContext(stdout_sink=sink)
    if inline:
        with pytest.raises(BrokenPipeError):
            subject.run_sync(
                context=context,
                output=RunOutputOptions(echo_stdout=True, delivery=None),
            )
        assert sink.owner is threading.current_thread(), "inline write left caller"
        return
    result = subject.run_sync(
        context=context,
        output=RunOutputOptions(echo_stdout=True, delivery=_patient_delivery()),
    )
    assert sink.owner is not None, "the mirror must attempt delivery"
    assert sink.owner is not threading.current_thread(), "write held the caller"
    assert result.stdout == "output\n", "failed presentation must preserve capture"
    stage = result.stages[-1] if isinstance(result, PipelineResult) else result
    assert any(
        item.error_category is EchoErrorCategory.DELIVERY_ERROR
        for item in stage.relay_fallbacks
    ), "the worker failure must be observable"


def test_omission_is_independent_of_capture_and_echo() -> None:
    """Use one finite policy even when presentation will be idle."""
    default = RunOutputOptions().delivery
    assert isinstance(default, BoundedDelivery), "omission must bound delivery"
    assert default.max_queued_bytes == 256 * 1024, "queue must be finite and nonempty"
    assert default.drain_grace_s == pytest.approx(0.05), (
        "the default must specify settlement"
    )
    for capture in (False, True):
        for echo in (False, True):
            options = RunOutputOptions(capture=capture, echo=echo)
            assert options.delivery == default, "routing must not select policy"
    custom = BoundedDelivery(7, 0)
    assert RunOutputOptions(delivery=custom).delivery == custom, (
        "preserve caller limits"
    )
    assert RunOutputOptions(delivery=None).delivery is None, "retain inline escape"


@pytest.mark.parametrize("binary", [True, False, None])
def test_binary_buffer_property_runs_on_worker(*, binary: bool | None) -> None:
    """Routing a byte mirror must not invoke a sink descriptor on the event loop."""
    accesses: list[threading.Thread] = []
    output = io.BytesIO()

    class BinarySink(io.StringIO):
        """Expose a binary view whose lookup is application code."""

        @property
        def buffer(self) -> io.BytesIO | None:
            """Record every descriptor invocation."""
            accesses.append(threading.current_thread())
            if binary is None:
                raise AttributeError
            return output if binary else None

    sink = BinarySink()
    command = python_builder()("-c", "print('binary')")
    result = command.run_bytes_sync(
        output=RunOutputOptions(echo_stdout=True, delivery=_patient_delivery()),
        context=ExecutionContext(stdout_sink=sink),
    )
    mirrored = output.getvalue() if binary else sink.getvalue().encode()
    assert mirrored == result.stdout == b"binary\n", "preserve raw bytes"
    assert not result.relay_fallbacks, "the text fallback must avoid delivery errors"
    assert accesses, "delivery must resolve the binary view"
    assert threading.current_thread() not in accesses, (
        "even sink attribute access can block the caller"
    )


def test_concurrent_commands_forward_the_delivery_policy() -> None:
    """A batch caller can still require inline collection and immediate errors."""
    from cuprum.concurrent import ConcurrentConfig, run_concurrent_sync

    command = python_builder()("-c", "print('output')")
    sink = _RejectingSink()
    context = ExecutionContext(stdout_sink=sink)
    options = ConcurrentConfig(echo_stdout=True, context=context)
    assert options.delivery == RunOutputOptions().delivery, "share command defaults"
    batch = run_concurrent_sync(
        command, command, config=dc.replace(options, delivery=_patient_delivery())
    )
    assert all(result.stdout == "output\n" for result in batch.results), (
        "each command must preserve capture"
    )
    assert sink.owner is not None, "the batch must attempt presentation"
    assert sink.owner is not threading.current_thread(), "the default held the loop"
    inline = ConcurrentConfig(echo_stdout=True, context=context, delivery=None)
    with pytest.raises(BrokenPipeError):
        run_concurrent_sync(command, config=inline)
    assert sink.owner is threading.current_thread(), "inline batch lost thread affinity"


@pytest.mark.parametrize("stages", [1, 2])
def test_expired_echo_does_not_spawn(tmp_path: pathlib.Path, stages: int) -> None:
    """A run with only echo still checks expiry before the first spawn."""
    from cuprum import _wait4_spawn

    marker = tmp_path / "spawned"
    command = python_builder()("-c", f"open({str(marker)!r}, 'w').close()")
    pipeline = command | command if stages == 2 else command
    output = RunOutputOptions(echo=True)
    boundary = _wait4_spawn if stages == 1 else asyncio
    method = "spawn_direct_process" if stages == 1 else "create_subprocess_exec"
    with mock.patch.object(boundary, method, wraps=getattr(boundary, method)) as spawn:
        with pytest.raises(TimeoutExpired) as expired:
            pipeline.run_sync(timeout=0, output=output)
        assert expired.value.timeout == 0, "retain the exhausted execution budget"
        spawn.assert_not_called()
        assert not marker.exists(), "an expired pipeline started a child"
        pipeline.run_sync(timeout=10, output=output)
        assert spawn.await_count == stages, (
            "the probe must observe all permitted stages"
        )
        assert marker.exists(), "a permitted stage must reach the marker"


def test_decoder_tail_survives_full_queue() -> None:
    """An incomplete UTF-8 suffix still reaches its decoder at EOF."""
    import codecs

    from cuprum._bounded_delivery import _DeliveryPayload, _DeliveryWorker
    from cuprum._delivery_payload import _TextFallback
    from cuprum.echo_events import EchoStream

    entered = threading.Event()
    release = threading.Event()

    class HeldFlush(io.StringIO):
        """Hold the first decoded chunk while the queue fills."""

        @property
        def buffer(self) -> None:
            """Offer only a text view."""
            return None

        def flush(self) -> None:
            """Signal the first chunk and wait for EOF admission."""
            entered.set()
            if not release.wait(5):
                raise TimeoutError

    sink = HeldFlush()
    stream = EchoStream.STDOUT
    worker = _DeliveryWorker({stream: sink}, 1)
    fallback = _TextFallback(codecs.getincrementaldecoder("utf-8")("replace"), 4)
    try:
        worker.admit_and_enqueue(
            stream, _DeliveryPayload(b"\xe2", 1, fallback), flush=True
        )
        assert entered.wait(2), "the first byte must be in flight"
        assert fallback.terminal_reserved, "accepted data reserves the decoder tail"
        worker.admit_and_enqueue(
            stream, _DeliveryPayload(b"\x82", 1, fallback), flush=True
        )
        assert worker.queued_bytes == 1, "the only data slot must be full"
        worker.admit_and_enqueue(
            stream, _DeliveryPayload(b"", 0, fallback, final=True), flush=True
        )
        assert not fallback.terminal_reserved, "EOF consumes the single reservation"
    finally:
        release.set()
        worker.close(5)
    assert sink.getvalue() == "\ufffd", "EOF must finalize the incomplete sequence"


def test_direct_binary_payload_without_text_fallback() -> None:
    """A binary destination without a buffer attribute receives raw bytes."""
    sink = io.BytesIO()
    worker = _DeliveryWorker({EchoStream.STDOUT: sink}, 8)
    raw = bytes([0, 255])
    try:
        worker.admit_and_enqueue(
            EchoStream.STDOUT, _DeliveryPayload(raw, len(raw)), flush=True
        )
    finally:
        result = worker.close(2)
    assert not result.failures, "direct binary delivery must not require decoding"
    assert sink.getvalue() == raw, "the sink must receive the original bytes"
