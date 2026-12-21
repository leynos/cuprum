"""Standalone child process used by the supervised coverage probe."""

_CHILD = """
import contextlib
import json
import os
import select
import signal
import socket
import sys
import time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready_read, ready_write = os.pipe()
decision_read, decision_write = os.pipe()
guardian_pid = os.fork()
if guardian_pid == 0:
    os.close(ready_read)
    os.close(decision_write)
    pid = os.fork()
    if pid == 0:
        os.close(decision_read)
        os.setsid()
        with open(os.environ["WORKER_MARKER"], "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        ready_mode = os.environ.get("WORKER_READY_MODE", "ready")
        if ready_mode == "ready":
            os.write(ready_write, b"1")
            os.close(ready_write)
        elif ready_mode == "stall":
            time.sleep(60)
        else:
            os._exit(0)
        while True:
            time.sleep(60)
    os.close(ready_write)

    def stop_worker() -> None:
        # Retain this direct-child relationship until waitpid finishes.
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        while True:
            try:
                os.waitpid(pid, 0)
                return
            except InterruptedError:
                continue
            except ChildProcessError:
                return

    owner_address = os.environ.get("CUPRUM_TEST_WORKER_OWNER")
    if owner_address:
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            channel.connect(owner_address)
            channel.sendall(f"own {pid}\\n".encode("ascii"))
        except OSError:
            channel.close()
            stop_worker()
            os.read(decision_read, 1)
            os.close(decision_read)
            os._exit(1)
        request = os.read(decision_read, 1)
        if request != b"r":
            stop_worker()
            channel.sendall(b"done")
            channel.close()
            os.close(decision_read)
            os._exit(0)
        while True:
            try:
                request = channel.recv(1)
                break
            except InterruptedError:
                continue
        stop_worker()
        if request == b"s":
            channel.sendall(b"done")
        channel.close()
    else:
        request = os.read(decision_read, 1)
        os.close(decision_read)
        if request != b"r":
            stop_worker()
    os._exit(0)
os.close(ready_write)
os.close(decision_read)
ready_timeout = float(os.environ.get("READINESS_TIMEOUT_S", "5.0"))
ready, _, _ = select.select([ready_read], [], [], ready_timeout)
ready_byte = os.read(ready_read, 1) if ready else b""
os.close(ready_read)
if ready_byte != b"1":
    if not ready:
        reason = f"worker did not signal readiness within {ready_timeout:g}s"
    elif ready_byte == b"":
        reason = "worker exited before signalling readiness"
    else:
        reason = f"worker signalled unexpected readiness byte {ready_byte!r}"
    os.write(decision_write, b"s")
    os.close(decision_write)
    os.waitpid(guardian_pid, 0)
    print(reason, file=sys.stderr, flush=True)
    raise SystemExit(1)
if "CUPRUM_TEST_WORKER_OWNER" not in os.environ:
    os.write(decision_write, b"r")
    os.close(decision_write)
    os.waitpid(guardian_pid, 0)
else:
    os.write(decision_write, b"r")
    os.close(decision_write)
if os.environ.get("WRITE_REPORT") == "1":
    fmt = os.environ.get("GC_COVERAGE_FORMAT", "json")
    formats = {
        "lcov": "TN:\\nSF:sample.py\\nLF:8\\nLH:7\\nend_of_record\\n",
        "cobertura": '<coverage line-rate="0.875"><packages/></coverage>\\n',
    }
    with open(os.environ["GC_COVERAGE_OUTPUT"], "w", encoding="utf-8") as handle:
        if fmt == "json":
            json.dump({"percent": 87.5, "files": ["sample.py"]}, handle)
        else:
            handle.write(formats[fmt])
print("coverage: 87.5%", flush=True)
print("coverage-note", file=sys.stderr, flush=True)
if os.environ.get("CHILD_STATUS") == "7":
    sys.exit(7)
if os.environ.get("CHILD_SIGNAL") == "1":
    os.kill(os.getpid(), signal.SIGKILL)
if os.environ.get("CHILD_SLEEP") == "1":
    while True:
        time.sleep(60)
sys.exit(0)
"""
