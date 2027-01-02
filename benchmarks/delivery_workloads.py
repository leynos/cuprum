"""Controlled presentation workloads for retained memory and settlement timing.

The delivery_bench driver uses these trials through make delivery-bench.
Blocked writes and flushes expose _bounded_delivery queue loss and the memory
cost of _delivery_admission permits. Public run_sync trials measure the whole
call, including event-loop shutdown.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import math
import pathlib as pth
import statistics
import sys
import threading
import time
import tracemalloc
import typing as typ

from benchmarks.sinks import TextBlackhole
from cuprum import Program, ProgramCatalogue, ProjectSettings, ScopeConfig, scoped, sh
from cuprum._bounded_delivery import (
    _DeliveryPayload,
    _DeliveryResources,
    _DeliveryWorker,
)
from cuprum._delivery_admission import _WorkerPool
from cuprum.echo_events import EchoStream
from cuprum.sh import BoundedDelivery, ExecutionContext, RunOutputOptions

_WATCHDOG_MARGIN_S = 10.0


@dc.dataclass(frozen=True, slots=True)
class _QueueCase:
    """Inputs for a burst held behind one entered operation."""

    capacity: int
    chunk_bytes: int
    chunks: int
    grace_s: float
    phase: str


class _MeasuredSink(TextBlackhole):
    """Count writes and optionally hold one operation until explicitly released."""

    def __init__(self, phase: str = "none", *, grace_s: float = 0.0) -> None:
        """Select the operation to hold until the measurement finishes."""
        self.phase = phase
        self.watchdog_s = grace_s + _WATCHDOG_MARGIN_S
        self.expired = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        self._chunk_sizes: list[int] = []

    def snapshot(self) -> list[int]:
        """Freeze one observation independently of any late delivery."""
        with self._lock:
            return self._chunk_sizes.copy()

    def _block(self, phase: str) -> None:
        """Hold the selected operation under a bounded outer watchdog."""
        if self.phase == phase:
            self.entered.set()
            if not self.release.wait(self.watchdog_s):
                self.expired.set()
                message = "delivery benchmark operation exceeded its watchdog"
                raise TimeoutError(message)

    @typ.override
    def write(self, s: str) -> int:
        """Count and discard one text chunk.

        Parameters
        ----------
        s : str
            Text accepted by the destination.

        Returns
        -------
        int
            Number of characters accepted.
        """
        self._block("write")
        byte_count = len(s.encode("utf-8"))
        with self._lock:
            self._chunk_sizes.append(byte_count)
        return len(s)

    @typ.override
    def flush(self) -> None:
        """Hold a flush when selected by the workload."""
        self._block("flush")


def _memory_bytes() -> dict[str, int]:
    """Read resident and virtual bytes for this Linux benchmark process."""
    lines = pth.Path("/proc/self/status").read_text(encoding="utf-8").splitlines()
    return {
        line.split(":")[0]: int(line.split()[1]) * 1024
        for line in lines
        if line.startswith(("VmRSS:", "VmSize:"))
    }


def _worker(
    sink: _MeasuredSink, capacity: int, pool: _WorkerPool | None = None
) -> _DeliveryWorker:
    """Construct the same ordered worker used by command presentation."""
    worker = _DeliveryWorker(
        destinations={EchoStream.STDOUT: sink, EchoStream.STDERR: sink},
        max_queued_bytes=capacity,
        resources=_DeliveryResources(_WorkerPool(1) if pool is None else pool),
    )
    worker.start()
    return worker


def _stop_worker(worker: _DeliveryWorker, sink: _MeasuredSink) -> None:
    """Release the controlled call and confirm thread termination."""
    sink.release.set()
    worker.close(0.0)
    worker.require_thread().join(2.0)
    if worker.require_thread().is_alive():
        message = "delivery benchmark worker failed to terminate after release"
        raise TimeoutError(message)
    if sink.expired.is_set():
        message = "watchdog invalidated the settlement measurement"
        raise TimeoutError(message)


def _queue_trial(case: _QueueCase) -> dict[str, object]:
    """Measure a fully synchronized queued burst and its settlement allowance."""
    if case.chunk_bytes > case.capacity:
        message = "initial chunk exceeds queue capacity"
        raise ValueError(message)
    payload = _DeliveryPayload("x" * case.chunk_bytes, case.chunk_bytes)
    sink = _MeasuredSink(case.phase, grace_s=case.grace_s)
    worker = _worker(sink, case.capacity)
    try:
        if worker.admit_and_enqueue(EchoStream.STDOUT, payload, flush=True).lost_bytes:
            message = "worker refused an admissible initial chunk"
            raise RuntimeError(message)
        if not sink.entered.wait(2.0):
            message = "delivery benchmark did not enter the blocking operation"
            raise TimeoutError(message)
        rejected = sum(
            worker.admit_and_enqueue(EchoStream.STDOUT, payload, flush=True).lost_bytes
            for _ in range(case.chunks)
        )
        queued = worker.queued_bytes
        started = time.monotonic()
        outcome = worker.close(case.grace_s)
        elapsed = time.monotonic() - started
        return {
            **dc.asdict(case),
            "queued_peak_source_bytes": queued,
            "active_payload_bytes": case.chunk_bytes,
            "adapter_retained_bytes": 0,
            "rejected_source_bytes": rejected,
            "unconfirmed_source_bytes": sum(
                entry.byte_count for entry in outcome.undelivered_bytes
            ),
            "settlement_seconds": elapsed,
        }
    finally:
        _stop_worker(worker, sink)


def _worker_memory(count: int) -> dict[str, object]:
    """Measure charged blocked workers before releasing every controlled sink."""
    pool = _WorkerPool(count)
    workers: list[_DeliveryWorker] = []
    with contextlib.ExitStack() as cleanup:
        if not tracemalloc.is_tracing():
            tracemalloc.start()
            cleanup.callback(tracemalloc.stop)
        before = _memory_bytes()
        allocated_before = tracemalloc.get_traced_memory()[0]
        for _ in range(count):
            sink = _MeasuredSink("write")
            worker = _worker(sink, 65536, pool)
            cleanup.callback(_stop_worker, worker, sink)
            workers.append(worker)
            worker.admit_and_enqueue(
                EchoStream.STDOUT, _DeliveryPayload("x", 1), flush=True
            )
            if not sink.entered.wait(2.0):
                message = "delivery benchmark memory worker did not enter write"
                raise TimeoutError(message)
        after = _memory_bytes()
        return {
            "workers": count,
            "resident_delta_bytes": after["VmRSS"] - before["VmRSS"],
            "virtual_delta_bytes": after["VmSize"] - before["VmSize"],
            "python_delta_bytes": tracemalloc.get_traced_memory()[0] - allocated_before,
            "threads_alive": sum(
                worker.require_thread().is_alive() for worker in workers
            ),
        }


def _command_trial(
    mode: str, payload_bytes: int, capacity: int, grace: float = 0.25
) -> dict[str, object]:
    """Measure a full synchronous command including asyncio loop shutdown."""
    program = Program(sys.executable)
    catalogue = ProgramCatalogue(
        projects=(
            ProjectSettings(
                name="delivery-benchmark",
                programs=(program,),
                documentation_locations=(),
                noise_rules=(),
            ),
        ),
    )
    command = sh.make(program, catalogue=catalogue)(
        "-c", f"import sys; sys.stdout.write('x' * {payload_bytes})"
    )
    sink = _MeasuredSink()
    options = RunOutputOptions(
        capture=True,
        echo_stdout=mode != "capture-only",
        echo_stderr=False,
        max_echo_line_bytes=None,
        delivery=BoundedDelivery(capacity, grace) if mode == "bounded" else None,
    )
    started = time.monotonic()
    with scoped(ScopeConfig(allowlist=frozenset({program}))):
        result = command.run_sync(
            output=options, context=ExecutionContext(stdout_sink=sink), timeout=5.0
        )
    elapsed = time.monotonic() - started
    capture_matches = result.stdout is not None and len(result.stdout) == payload_bytes
    if not capture_matches or not result.ok:
        message = "delivery benchmark command did not preserve complete capture"
        raise RuntimeError(message)
    return {
        "mode": mode,
        "grace_s": grace if mode == "bounded" else None,
        "capacity": capacity,
        "source_bytes": payload_bytes,
        "captured_bytes": len(result.stdout or ""),
        **_delivered_sizes(sink.snapshot()),
        "full_run_sync_seconds": elapsed,
    }


def _percentiles(samples: list[float]) -> dict[str, float]:
    """Summarize measured timings without extrapolating beyond observed samples."""
    ordered = sorted(samples)
    return {
        "median": statistics.median(ordered),
        "p95": ordered[math.ceil(len(ordered) * 0.95) - 1],
        "max": ordered[-1],
    }


def _delivered_sizes(chunks: list[int]) -> dict[str, int | list[int]]:
    """Derive both row fields from one immutable observation interval."""
    return {"delivered_bytes": sum(chunks), "chunk_sizes_bytes": chunks}
