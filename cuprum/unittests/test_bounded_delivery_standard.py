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


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX pipe blocking modes")
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_full_standard_pipe_allows_normal_exit(stream: str) -> None:
    """An abandoned write must leave the interpreter's shutdown flush free."""
    script = textwrap.dedent("""
        import os
        import resource
        import sys
        from cuprum import RunOutputOptions
        from cuprum.echo_events import EchoErrorCategory
        from tests.helpers.catalogue import python_builder

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        stream = sys.argv[1]
        fd = getattr(sys, stream).fileno()
        os.set_blocking(fd, False)
        try:
            while True:
                os.write(fd, b'x' * 4096)
        except BlockingIOError:
            os.set_blocking(fd, True)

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
    reader, writer = os.pipe()
    try:
        # communicate() would drain the blocked stream if we used PIPE for it.
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - isolated shutdown probe.
            [sys.executable, "-c", script, stream],
            stdout=writer if stream == "stdout" else subprocess.PIPE,
            stderr=writer if stream == "stderr" else subprocess.PIPE,
            check=False,
            timeout=10,
        )
    finally:
        os.close(writer)
        os.close(reader)
    assert completed.returncode == 0, (completed.returncode, completed.stderr)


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
