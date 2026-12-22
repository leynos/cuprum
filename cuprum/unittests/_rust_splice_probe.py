"""Child-process probes for the Rust pipeline broken-pipe regression.

The broken-pipe pump exercise deliberately keeps the source pipe open while
flooding it: a pump that ignores the downstream close drains that source
forever. Running the probe in a child process lets the parent test impose a
deadline, then terminate and reap the child instead of releasing descriptors
from under a live native worker or leaving worker threads in the test runner.
"""

from __future__ import annotations

import dataclasses as dc
import json
import os
import select
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed module argv, no shell.
import sys
import threading
import typing as typ
from pathlib import Path

from cuprum._pipeline_pump_entry import rust_pump_pipeline_stream
from cuprum._streams_rs import rust_pump_stream
from cuprum.unittests._rust_stream_test_support import (
    _is_descriptor_open,
    _OwnedDescriptor,
    _safe_close,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PIPELINE = "pipeline"
_DRAINING = "draining"
_STUCK = "stuck"
_MODES = (_PIPELINE, _DRAINING, _STUCK)

_PROBE_TIMEOUT_S = 0.5
_READY_TIMEOUT_S = 10.0
_REAP_TIMEOUT_S = 5.0
_CHILD_JOIN_TIMEOUT_S = 5.0
_CHUNK_BYTES = 8192
_BUFFER_SIZE = 64 * 1024
_CHILD_ARG_COUNT = 2
_USAGE_EXIT = 2


@dc.dataclass(frozen=True, slots=True)
class _ProbeOutcome:
    """Result of one child-process broken-pipe probe."""

    timed_out: bool
    ready: bool
    returncode: int | None
    payload: dict[str, object] | None
    stdout: str
    stderr: str

    @property
    def reaped(self) -> bool:
        """Whether the parent waited for and reaped the child."""
        return self.returncode is not None


def _run_probe_child(
    mode: str,
    *,
    timeout_s: float = _PROBE_TIMEOUT_S,
) -> _ProbeOutcome:
    """Run one probe mode in a child process and reap it if it overruns."""
    if mode not in _MODES:
        msg = f"unknown probe mode: {mode!r}"
        raise ValueError(msg)
    ready_read, ready_write = os.pipe()
    read_owner = _OwnedDescriptor(ready_read)
    write_owner = _OwnedDescriptor(ready_write)
    try:
        with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell.
            [
                sys.executable,
                "-m",
                "cuprum.unittests._rust_splice_probe",
                mode,
                str(ready_write),
            ],
            cwd=_repository_root(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            pass_fds=(ready_write,),
        ) as process:
            write_owner.close()
            try:
                return _collect_probe(process, ready_read, timeout_s)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                raise
    finally:
        write_owner.close()
        read_owner.close()


def _collect_probe(
    process: subprocess.Popen[str],
    ready_read: int,
    timeout_s: float,
) -> _ProbeOutcome:
    """Wait for readiness, impose the deadline, and collect the child's result."""
    ready = _wait_for_ready(ready_read)
    if not ready:
        stdout, stderr = _terminate_and_collect(process)
        return _ProbeOutcome(
            timed_out=False,
            ready=False,
            returncode=process.returncode,
            payload=_parse_payload(stdout),
            stdout=stdout,
            stderr=stderr,
        )
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        stdout, stderr = _terminate_and_collect(process)
        return _ProbeOutcome(
            timed_out=True,
            ready=True,
            returncode=process.returncode,
            payload=None,
            stdout=stdout,
            stderr=stderr,
        )
    return _ProbeOutcome(
        timed_out=False,
        ready=True,
        returncode=process.returncode,
        payload=_parse_payload(stdout),
        stdout=stdout,
        stderr=stderr,
    )


def _repository_root() -> str:
    """Return the repository root used as the child process working directory."""
    return str(Path(__file__).resolve().parents[2])


def _wait_for_ready(ready_read: int) -> bool:
    """Wait for the child's readiness byte without blocking indefinitely."""
    readable, _, _ = select.select([ready_read], [], [], _READY_TIMEOUT_S)
    return bool(readable) and os.read(ready_read, 1) == b"R"


def _terminate_and_collect(
    process: subprocess.Popen[str],
) -> tuple[str, str]:
    """Terminate a child process, escalating to kill, and reap it."""
    if process.poll() is None:
        process.terminate()
    try:
        return process.communicate(timeout=_REAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.communicate()


def _parse_payload(stdout: str) -> dict[str, object] | None:
    """Parse the child's final JSON line, or return ``None`` when absent."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        decoded = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _signal_ready(ready_fd: int) -> None:
    """Tell the parent that the child reached its pump boundary."""
    os.write(ready_fd, b"R")
    _safe_close(ready_fd)


def _flood(
    write_fd: int,
    stop: threading.Event,
    errors: list[OSError],
) -> None:
    """Write into the source pipe until the reader is released."""
    chunk = b"x" * _CHUNK_BYTES
    try:
        while not stop.is_set():
            os.write(write_fd, chunk)
    except BrokenPipeError:
        pass
    except OSError as exc:
        errors.append(exc)
    finally:
        _safe_close(write_fd)


@dc.dataclass(slots=True)
class _FloodWriter:
    """Own the producer thread that keeps the source pipe busy."""

    stop: threading.Event
    errors: list[OSError]
    thread: threading.Thread

    @classmethod
    def start(cls, write_fd: int) -> _FloodWriter:
        """Start writing to ``write_fd`` until released or broken."""
        stop = threading.Event()
        errors: list[OSError] = []
        thread = threading.Thread(
            target=_flood,
            args=(write_fd, stop, errors),
            daemon=True,
        )
        thread.start()
        return cls(stop=stop, errors=errors, thread=thread)

    def release(self, reader_fd: int) -> None:
        """Close the reader and join the producer when its write breaks."""
        self.stop.set()
        _safe_close(reader_fd)
        self.thread.join(_CHILD_JOIN_TIMEOUT_S)

    @property
    def is_stuck(self) -> bool:
        """Whether the producer outlived the bounded join."""
        return self.thread.is_alive()


@dc.dataclass(frozen=True, slots=True)
class _PumpRun:
    """What one native pump thread reported before any join expired."""

    stuck: bool
    outcome: tuple[int, bool] | None
    error: Exception | None


def _run_pipeline_pump(
    ready_fd: int,
    src_read_fd: int,
    dst_write_fd: int,
) -> _PumpRun:
    """Run the stop-at-close pump with a bounded join."""
    outcome: list[tuple[int, bool]] = []
    errors: list[Exception] = []

    def pump() -> None:
        """Run the native pipeline pump and retain its result or failure."""
        try:
            outcome.append(
                rust_pump_pipeline_stream(
                    src_read_fd,
                    dst_write_fd,
                    buffer_size=_BUFFER_SIZE,
                )
            )
        except Exception as exc:  # ruff: ignore[blind-except] - reported to the parent test
            errors.append(exc)

    _signal_ready(ready_fd)
    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    thread.join(_CHILD_JOIN_TIMEOUT_S)
    return _PumpRun(
        stuck=thread.is_alive(),
        outcome=outcome[0] if outcome else None,
        error=errors[0] if errors else None,
    )


def _pipeline_payload(
    pump_run: _PumpRun,
    *,
    reader_was_open: bool,
    writer: _FloodWriter,
) -> dict[str, object]:
    """Build the child's JSON result from the pump and producer state."""
    if pump_run.stuck:
        return {"status": "pump_stuck"}
    if pump_run.error is not None:
        return {
            "status": "pump_error",
            "error": f"{type(pump_run.error).__name__}: {pump_run.error}",
        }
    if writer.is_stuck:
        return {"status": "writer_stuck"}
    if writer.errors:
        error = writer.errors[0]
        return {"status": "writer_error", "error": f"{type(error).__name__}: {error}"}
    if pump_run.outcome is None:
        return {"status": "no_outcome"}
    bytes_pumped, downstream_closed = pump_run.outcome
    return {
        "status": "ok",
        "bytes_pumped": bytes_pumped,
        "downstream_closed": downstream_closed,
        "reader_was_open": reader_was_open,
    }


def _probe_pipeline(ready_fd: int) -> dict[str, object]:
    """Run the stop-at-close pump against a closed downstream."""
    src_read_fd, src_write_fd = os.pipe()
    dst_read_fd, dst_write_fd = os.pipe()
    writer = _FloodWriter.start(src_write_fd)
    _safe_close(dst_read_fd)
    pump_run = _run_pipeline_pump(ready_fd, src_read_fd, dst_write_fd)
    reader_was_open = _is_descriptor_open(src_read_fd)
    writer.release(src_read_fd)
    return _pipeline_payload(pump_run, reader_was_open=reader_was_open, writer=writer)


def _probe_draining(ready_fd: int) -> dict[str, object]:
    """Run the standalone drain-to-EOF pump against a closed downstream."""
    src_read_fd, src_write_fd = os.pipe()
    dst_read_fd, dst_write_fd = os.pipe()
    writer = _FloodWriter.start(src_write_fd)
    _safe_close(dst_read_fd)
    _signal_ready(ready_fd)
    try:
        transferred = rust_pump_stream(src_read_fd, dst_write_fd)
    except OSError as exc:
        return {
            "status": "draining_error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    writer.release(src_read_fd)
    return {"status": "draining_returned", "bytes": transferred}


def _probe_stuck(ready_fd: int) -> dict[str, object]:
    """Simulate a pump that never returns so the timeout path is exercised."""
    _signal_ready(ready_fd)
    threading.Event().wait()
    return {"status": "stuck_returned"}


def _write_payload(payload: dict[str, object]) -> None:
    """Write one JSON result line to standard output."""
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _child_main(argv: cabc.Sequence[str]) -> int:
    """Run one child probe mode and write its result to standard output."""
    if len(argv) != _CHILD_ARG_COUNT:
        sys.stderr.write("usage: _rust_splice_probe MODE READY_FD\n")
        return _USAGE_EXIT
    mode, ready_arg = argv
    try:
        ready_fd = int(ready_arg)
    except ValueError:
        sys.stderr.write(f"invalid readiness descriptor: {ready_arg!r}\n")
        return _USAGE_EXIT
    if mode == _PIPELINE:
        payload = _probe_pipeline(ready_fd)
    elif mode == _DRAINING:
        payload = _probe_draining(ready_fd)
    elif mode == _STUCK:
        payload = _probe_stuck(ready_fd)
    else:
        sys.stderr.write(f"unknown probe mode: {mode!r}\n")
        return _USAGE_EXIT
    _write_payload(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(_child_main(sys.argv[1:]))


__all__ = [
    "_DRAINING",
    "_PIPELINE",
    "_PROBE_TIMEOUT_S",
    "_STUCK",
    "_ProbeOutcome",
    "_run_probe_child",
]
