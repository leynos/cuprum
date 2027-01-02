"""Exercise interpreter shutdown with a full, unread standard pipe."""

from __future__ import annotations

import json
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - isolate interpreter shutdown.
import sys
import textwrap

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

_PIPE_PROBE = textwrap.dedent("""
        import os
        import io
        import logging
        import threading
        import resource
        import sys
        from cuprum import ExecutionContext, RunOutputOptions
        from cuprum.echo_events import EchoErrorCategory
        from tests.helpers.catalogue import python_builder

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        mode = sys.argv[1]
        stream = "stdout" if mode == "stdout" else "stderr"
        fd = getattr(sys, stream).fileno()
        os.set_blocking(fd, False)
        try:
            while True:
                os.write(fd, b'x' * 4096)
        except BlockingIOError:
            os.set_blocking(fd, True)

        if mode in {"warning", "configured"}:
            class FailedSink(io.StringIO):
                def write(self, data):
                    raise OSError("private failure text")

            log = io.StringIO()
            if mode == "configured":
                logging.getLogger().addHandler(logging.StreamHandler(log))
            result = python_builder()("-c", "print('retained')").run_sync(
                timeout=3, output=RunOutputOptions(echo_stdout=True),
                context=ExecutionContext(stdout_sink=FailedSink()),
            )
            if result.stdout != "retained\\n" or not any(
                item.error_category is EchoErrorCategory.DELIVERY_ERROR
                for item in result.relay_fallbacks
            ):
                sys.exit(4)
            print("returned", flush=True)
            for thread in threading.enumerate():
                if thread.name == "cuprum-output-delivery":
                    thread.join(2)
                    if thread.is_alive():
                        sys.exit(5)
            expected = "presentation_delivery_failed\\n" if mode == "configured" else ""
            if log.getvalue() != expected:
                sys.exit(6)
            sys.exit(0)

        command = python_builder()("-c", f"import sys; sys.{stream}.write('y'*16384)")
        result = command.run_sync(
            timeout=3, output=RunOutputOptions(**{"echo_" + stream: True})
        )
        if getattr(result, stream) != 'y' * 16384:
            sys.exit(2)
        if not any(item.error_category is EchoErrorCategory.UNDELIVERED
                   for item in result.relay_fallbacks):
            sys.exit(3)
    """)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX pipe blocking modes")
@pytest.mark.parametrize("stream", ["stdout", "stderr", "warning", "configured"])
def test_full_standard_pipe_allows_normal_exit(stream: str) -> None:
    """Neither echo nor fallback logging may block interpreter shutdown."""
    reader, writer = os.pipe()
    try:
        # communicate() would drain the blocked stream if we used PIPE for it.
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - isolated shutdown probe.
            [sys.executable, "-c", _PIPE_PROBE, stream],
            stdout=writer if stream == "stdout" else subprocess.PIPE,
            stderr=subprocess.PIPE if stream == "stdout" else writer,
            check=False,
            timeout=10,
        )
    finally:
        os.close(writer)
        os.close(reader)
    assert completed.returncode == 0, (completed.returncode, completed.stderr)
    if stream in {"warning", "configured"}:
        assert completed.stdout == b"returned\n", "the public call must return"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@settings(max_examples=12, deadline=None)  # Each child has its own watchdog.
@given(
    prefix=st.text(),
    pair=st.tuples(st.integers(0xD800, 0xDBFF), st.integers(0xDC00, 0xDFFF)),
    suffix=st.text(),
)
def test_standard_blocks_share_a_signature_free_byte_stream(
    newline: str, prefix: str, pair: tuple[int, int], suffix: str
) -> None:
    """Generated blocks keep protocol LF and cannot insert an embedded BOM."""
    high, low = pair
    value = prefix + chr(high) + "/" + chr(low) + suffix
    script = textwrap.dedent("""
        import json
        import sys
        from cuprum._delivery_standard import _write_standard

        sys.stdout.reconfigure(encoding="utf-8-sig", newline=sys.argv[1])
        for block in ("::group::café\\n", json.load(sys.stdin), "::endgroup::\\n"):
            if not _write_standard(sys.stdout, block):
                sys.exit(2)
    """)
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - isolate stream configuration.
        [sys.executable, "-c", script, newline],
        input=json.dumps(value).encode("ascii"),
        capture_output=True,
        check=True,
        timeout=10,
    )
    expected = f"::group::café\n{value}::endgroup::\n"
    assert completed.stdout == expected.encode("utf-8", errors="backslashreplace"), (
        "bounded framing must keep one UTF-8 byte stream with LF terminators"
    )


_NONBLOCKING_PROBE = textwrap.dedent("""
    import fcntl
    import os
    import sys
    from cuprum import RunOutputOptions
    from cuprum._delivery_standard import _write_standard
    from cuprum.echo_events import EchoErrorCategory
    from tests.helpers.catalogue import python_builder

    reader, writer = os.pipe()
    os.dup2(writer, 1)
    os.close(writer)
    os.set_blocking(1, False)
    capacity = fcntl.fcntl(reader, fcntl.F_GETPIPE_SZ)
    if sys.argv[1] == "short":
        # Drain only after a short write. A wrongly admitted retry now has room.
        received = bytearray()
        def admit():
            if not admit.started:
                admit.started = True
                return True
            received.extend(os.read(reader, capacity))
            return False
        admit.started = False
        if not _write_standard(sys.stdout, b'a' * capacity + b'b' * capacity, admit):
            raise AssertionError("standard path was bypassed")
        os.set_blocking(reader, False)
        try:
            received.extend(os.read(reader, capacity))
        except BlockingIOError:
            pass
        if received != b'a' * capacity:
            raise AssertionError("expected only the first admitted pipeful")
    else:
        if os.write(1, b'x' * capacity) != capacity:
            raise AssertionError("pipe must be full")
        try:
            _write_standard(sys.stdout, b'y', iter([True, False]).__next__)
        except BlockingIOError as error:
            if str(error) != "standard stream made no write progress":
                raise
        else:
            raise AssertionError("a zero-progress write must fail")
        result = python_builder()("-c", "print('retained')").run_sync(
            timeout=3, output=RunOutputOptions(echo_stdout=True),
        )
        # Settlement may abandon the queued write before the worker runs.
        losses = {EchoErrorCategory.DELIVERY_ERROR, EchoErrorCategory.UNDELIVERED}
        if result.stdout != "retained\\n" or not any(
            item.error_category in losses for item in result.relay_fallbacks
        ):
            raise AssertionError("expected capture and reported delivery loss")
    os.close(reader)
""")


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux F_GETPIPE_SZ")
@pytest.mark.parametrize("scenario", ["short", "stalled"])
def test_nonblocking_standard_write(scenario: str) -> None:
    """Exercise raw write progress and retry admission on a real standard pipe."""
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - isolate descriptor changes.
        [sys.executable, "-c", _NONBLOCKING_PROBE, scenario],
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, (scenario, completed.stderr)
