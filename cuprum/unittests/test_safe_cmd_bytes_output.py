"""Unit tests for the byte-exact ``run_bytes()`` command path.

Covers the explicit binary-output mode beside the text-mode behaviour in
``test_safe_cmd_output.py``: both entry points, disabled capture, the
presentation sink's binary buffer, and the option combinations bytes mode
refuses before it spawns.

The child writes a payload no decoder can round-trip — every byte value, then
an invalid UTF-8 sequence and a NUL — so a run that quietly decoded would fail
rather than pass by luck.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import io
import typing as typ

import pytest

from cuprum import sh
from cuprum.context import ScopeConfig
from cuprum.echo_events import EchoErrorCategory, EchoStream
from cuprum.sh import (
    BytesCommandResult,
    CapturedResult,
    CommandResult,
    ExecutionContext,
    RunOutputOptions,
    StdinInput,
    scoped,
)
from tests.helpers.catalogue import (
    python_builder as build_python_builder,
)
from tests.helpers.catalogue import (
    python_catalogue,
)
from tests.helpers.execution import _RunKwargs

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum.events import ExecEvent
    from cuprum.lines import LineEvent
    from cuprum.program import Program
    from cuprum.sh import SafeCmd

# Every byte value, then a byte no UTF-8 sequence can start with, a NUL, a
# second such byte, and a lone continuation byte. A decoding run replaces the
# invalid sequences and keeps the rest, so any difference is the mode leaking.
_FAILING_PAYLOAD = bytes(range(256)) + b"\xff\x00\xfe\x80"
_WRITE_BOTH_STREAMS = (
    "import sys;"
    f"sys.stdout.buffer.write({_FAILING_PAYLOAD!r});"
    f"sys.stderr.buffer.write({_FAILING_PAYLOAD!r})"
)
_ECHO_STDIN = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
# The child writes the payload to both streams and only then fails, so one run
# pins both facts at once: the non-zero exit and the bytes it did not truncate.
_FAILURE_CODE = 3
_WRITE_BOTH_STREAMS_AND_FAIL = (
    "import sys;"
    f"sys.stdout.buffer.write({_FAILING_PAYLOAD!r});"
    f"sys.stderr.buffer.write({_FAILING_PAYLOAD!r});"
    f"raise SystemExit({_FAILURE_CODE})"
)


type BytesExecuteFn = cabc.Callable[[SafeCmd, _RunKwargs], BytesCommandResult]


@dc.dataclass(frozen=True, slots=True)
class ObserveScope:
    """An allowlist paired with a command it admits."""

    allowlist: frozenset[Program]
    cmd: SafeCmd


def _run_bytes_async(cmd: SafeCmd, kwargs: _RunKwargs) -> BytesCommandResult:
    """Execute a command through the asynchronous byte-exact entry point."""
    return asyncio.run(cmd.run_bytes(**kwargs))


def _run_bytes_sync(cmd: SafeCmd, kwargs: _RunKwargs) -> BytesCommandResult:
    """Execute a command through the synchronous byte-exact entry point."""
    return cmd.run_bytes_sync(**kwargs)


@pytest.fixture(
    params=[_run_bytes_async, _run_bytes_sync],
    ids=["run_bytes()", "run_bytes_sync()"],
)
def byte_entry_point(request: pytest.FixtureRequest) -> BytesExecuteFn:
    """Provide each byte-exact entry point behind one callable shape."""
    return typ.cast("BytesExecuteFn", request.param)


@pytest.fixture
def python_builder() -> cabc.Callable[..., SafeCmd]:
    """Provide a SafeCmd builder for the current Python interpreter."""
    return build_python_builder()


@pytest.fixture
def bytes_cmd(python_builder: cabc.Callable[..., SafeCmd]) -> SafeCmd:
    """Build the command whose two streams carry the binary payload."""
    return python_builder("-c", _WRITE_BOTH_STREAMS)


@pytest.fixture
def failing_cmd(python_builder: cabc.Callable[..., SafeCmd]) -> SafeCmd:
    """Build the command that writes the payload and then exits non-zero."""
    return python_builder("-c", _WRITE_BOTH_STREAMS_AND_FAIL)


@pytest.fixture
def observe_scope() -> ObserveScope:
    """Provide an allowlist and a binary-payload command it admits.

    Both must come from one catalogue: the allowlist admits only the program
    that catalogue registered, so a command built from a second catalogue
    would be refused before the drain this test exercises.

    Returns
    -------
    ObserveScope
        The allowlist and the command it admits.
    """
    catalogue, python_program = python_catalogue()
    python = sh.make(python_program, catalogue=catalogue)
    return ObserveScope(
        allowlist=catalogue.allowlist,
        cmd=python("-c", _WRITE_BOTH_STREAMS),
    )


def test_byte_exact_capture_round_trips_both_streams(
    byte_entry_point: BytesExecuteFn,
    bytes_cmd: SafeCmd,
) -> None:
    """Both captured streams hold the child's bytes, decoded nowhere."""
    result = byte_entry_point(bytes_cmd, {})

    assert isinstance(result, BytesCommandResult), (
        f"run_bytes must report a BytesCommandResult, got {type(result).__name__}"
    )
    assert result.stdout == _FAILING_PAYLOAD, (
        f"stdout must survive byte-for-byte, got {result.stdout!r}"
    )
    assert result.stderr == _FAILING_PAYLOAD, (
        f"stderr must survive byte-for-byte, got {result.stderr!r}"
    )
    assert result.exit_code == 0, "the child exits cleanly after writing"


def test_byte_exact_capture_reports_a_failing_child(
    byte_entry_point: BytesExecuteFn,
    failing_cmd: SafeCmd,
) -> None:
    """A non-zero byte run reports the failure and keeps the bytes it captured.

    Failure is the half of the result contract the passing runs cannot pin: an
    implementation that reported ``ok`` unconditionally, or that read success
    out of the captured stream rather than the exit status, satisfies every
    test above and fails here. The child writes before it fails, so the run
    must report both facts at once rather than trading one for the other.
    """
    result = byte_entry_point(failing_cmd, {})

    assert isinstance(result, BytesCommandResult), (
        f"run_bytes must report a BytesCommandResult, got {type(result).__name__}"
    )
    assert result.exit_code == _FAILURE_CODE, (
        f"the child's exit status must reach the result, got {result.exit_code}"
    )
    assert result.ok is False, (
        "a non-zero exit must report ok=False, not merely carry the exit code"
    )
    assert result.stdout == _FAILING_PAYLOAD, (
        f"a failing run must still keep its stdout bytes, got {result.stdout!r}"
    )
    assert result.stderr == _FAILING_PAYLOAD, (
        f"a failing run must still keep its stderr bytes, got {result.stderr!r}"
    )


def test_text_mode_is_unchanged_beside_the_byte_exact_entry_point(
    bytes_cmd: SafeCmd,
) -> None:
    """The ordinary entry point decodes into the captured text result subtype."""
    result = asyncio.run(bytes_cmd.run())

    assert type(result) is CapturedResult, (
        f"run() must report a CapturedResult, got {type(result).__name__}"
    )
    assert isinstance(result, CommandResult), (
        "CapturedResult must remain usable through the CommandResult base type"
    )
    assert result.stdout == _FAILING_PAYLOAD.decode("utf-8", errors="replace"), (
        "run() must keep decoding with the configured error handler, got "
        f"{result.stdout!r}"
    )


def test_captured_stream_with_no_output_is_empty_bytes(
    python_builder: cabc.Callable[..., SafeCmd],
) -> None:
    """A captured stream the child left untouched reports ``b""``, not ``None``."""
    quiet = python_builder("-c", "pass")

    result = asyncio.run(quiet.run_bytes())

    assert result.stdout == b"", f"an empty capture is b'' , got {result.stdout!r}"
    assert result.stderr == b"", f"an empty capture is b'' , got {result.stderr!r}"


def test_disabled_capture_reports_none_for_both_streams(bytes_cmd: SafeCmd) -> None:
    """``capture=False`` yields ``None`` in bytes mode exactly as in text mode."""
    result = _run_bytes_async(bytes_cmd, {"output": RunOutputOptions(capture=False)})

    assert result.stdout is None, (
        f"a disabled capture must report None, got {result.stdout!r}"
    )
    assert result.stderr is None, (
        f"a disabled capture must report None, got {result.stderr!r}"
    )


def test_echo_presents_bytes_through_the_sink_binary_buffer(bytes_cmd: SafeCmd) -> None:
    """Echoed bytes reach a sink's binary buffer without a decoding detour."""
    sink = _BinaryRecordingSink()

    result = _run_bytes_async(
        bytes_cmd,
        {
            "output": RunOutputOptions(echo=True),
            "context": ExecutionContext(
                stdout_sink=typ.cast("typ.IO[str]", sink),
                stderr_sink=typ.cast("typ.IO[str]", sink),
            ),
        },
    )

    assert result.stdout == _FAILING_PAYLOAD, "capture must be unaffected by echo"
    presented = sink.buffer.getvalue()
    assert _FAILING_PAYLOAD in presented, (
        f"the echoed payload must reach the sink's buffer intact, got {presented!r}"
    )
    assert not sink.writes, (
        "a binary sink must be written through its buffer, never as decoded "
        f"text, got {sink.writes!r}"
    )


def test_capture_survives_a_text_only_sink_encode_failure(bytes_cmd: SafeCmd) -> None:
    """A sink that cannot render the bytes still leaves the capture intact."""
    sink = _AsciiOnlySink()

    result = _run_bytes_async(
        bytes_cmd,
        {
            "output": RunOutputOptions(echo=True, delivery=None),
            "context": ExecutionContext(
                stdout_sink=typ.cast("typ.IO[str]", sink),
                stderr_sink=typ.cast("typ.IO[str]", sink),
            ),
        },
    )

    assert sink.attempted, "the sink must have been offered the payload"
    assert result.stdout == _FAILING_PAYLOAD, (
        "capture is taken from the child's stream, not the sink, so a render "
        f"failure cannot truncate it; got {result.stdout!r}"
    )
    assert result.stderr == _FAILING_PAYLOAD, (
        f"the untouched stream's capture must be complete too, got {result.stderr!r}"
    )
    disabled = {fallback.stream for fallback in result.relay_fallbacks}
    assert disabled == {EchoStream.STDOUT, EchoStream.STDERR}, (
        "each stream whose sink rejected the payload must be reported as "
        f"disabled, got {result.relay_fallbacks!r}"
    )
    assert {fallback.error_category for fallback in result.relay_fallbacks} == {
        EchoErrorCategory.UNICODE_ENCODE
    }, (
        "the reported category must name the encoding failure, got "
        f"{result.relay_fallbacks!r}"
    )


def _marker_python_source(marker: Path) -> str:
    """Return a child that creates ``marker`` as soon as it runs."""
    return f"import pathlib; pathlib.Path({str(marker)!r}).write_text('spawned')"


def _assert_refused_without_spawning(
    execute: BytesExecuteFn,
    cmd: SafeCmd,
    marker: Path,
) -> None:
    """Assert the refusal arrives without the child ever starting."""
    observed: list[LineEvent] = []

    def observe(event: LineEvent) -> None:
        """Record a line event, which must never arrive."""
        observed.append(event)

    with pytest.raises(ValueError, match="on_line"):
        execute(cmd, {"output": RunOutputOptions(on_line=observe)})

    assert not observed, "the rejection must happen before any line is observed"
    assert not marker.exists(), (
        "the child must never be spawned, but it ran far enough to create "
        f"{marker}; a spawned child that raised before observing would pass a "
        "check that only looks at the callback"
    )


def test_line_observation_is_refused_before_the_child_spawns(
    byte_entry_point: BytesExecuteFn,
    python_builder: cabc.Callable[..., SafeCmd],
    tmp_path: Path,
) -> None:
    """``on_line`` cannot be honoured in bytes mode, and says so up front.

    The refusal is asserted two ways because the return value alone cannot
    distinguish the guarantees: a run that spawned the child and only then
    raised would still raise ``ValueError``, and would still deliver no line
    event. The child here creates a marker file as its first act, so the
    marker's absence is what proves the pre-spawn guarantee on each entry
    point rather than only the rejection result.
    """
    marker = tmp_path / "spawned.txt"
    cmd = python_builder("-c", _marker_python_source(marker))

    _assert_refused_without_spawning(byte_entry_point, cmd, marker)


def test_observe_hooks_do_not_break_byte_exact_capture(
    observe_scope: ObserveScope,
) -> None:
    """A registered observe hook must not cost bytes mode its exactness.

    The observe machinery supplies an internal line sink the caller never
    asked for, so a run that merely *has* a hook registered must still return
    the child's bytes. Both channels must hold at once: the capture stays
    byte-exact, and the observer receives the decoded line.

    The observer half is asserted against an independently derived oracle
    rather than by truthiness, which would pass against a hook handed the
    wrong stream or an undecoded payload. The payload carries invalid UTF-8,
    so the lines also prove the observer renders a replacement view — in a
    byte run the capture's policy governs the capture alone.
    """
    observed: list[tuple[str, str]] = []

    def hook(event: ExecEvent) -> None:
        """Record the stream and decoded line the run publishes."""
        if event.line is not None:
            observed.append((event.phase, event.line))

    with scoped(ScopeConfig(allowlist=observe_scope.allowlist)), sh.observe(hook):
        result = _run_bytes_sync(observe_scope.cmd, {})

    assert result.stdout == _FAILING_PAYLOAD, (
        f"an observe hook must not decode the captured payload, got {result.stdout!r}"
    )
    assert result.stderr == _FAILING_PAYLOAD, (
        f"stderr must stay byte-exact beside a hook, got {result.stderr!r}"
    )

    oracle = _FAILING_PAYLOAD.decode("utf-8", errors="replace").splitlines()
    for stream in ("stdout", "stderr"):
        assert [line for phase, line in observed if phase == stream] == oracle, (
            f"the observer must receive the child's decoded {stream} lines, "
            f"got {observed!r}"
        )


def test_observe_hooks_cannot_end_a_strict_byte_run(
    byte_entry_point: BytesExecuteFn,
    observe_scope: ObserveScope,
) -> None:
    """An observer renders a view, so its decode cannot decide a byte run's fate.

    Reading the caller's error policy in the observer's decoder would let a
    hook the caller never asked for end the run: under ``errors="strict"`` the
    invalid tail raises :class:`UnicodeDecodeError` from the drain's read loop
    before the captured bytes are returned. In a byte run the capture is the
    only place the policy governs, so the byte run must survive an ambient
    observer and still hand back the child's own bytes. Both entry points are
    exercised, since the defect lived in the shared drain rather than in either
    wrapper.
    """
    observed: list[tuple[str, str]] = []

    def hook(event: ExecEvent) -> None:
        """Record each decoded line, which must not raise on the invalid tail."""
        if event.line is not None:
            observed.append((event.phase, event.line))

    with scoped(ScopeConfig(allowlist=observe_scope.allowlist)), sh.observe(hook):
        result = byte_entry_point(
            observe_scope.cmd,
            {"context": ExecutionContext(errors="strict")},
        )

    assert result.stdout == _FAILING_PAYLOAD, (
        "a strict byte run must survive an ambient observer and keep the child's "
        f"stdout bytes, got {result.stdout!r}"
    )
    assert result.stderr == _FAILING_PAYLOAD, (
        f"a strict byte run must keep the child's stderr bytes, got {result.stderr!r}"
    )

    oracle = _FAILING_PAYLOAD.decode("utf-8", errors="replace").splitlines()
    for stream in ("stdout", "stderr"):
        assert [line for phase, line in observed if phase == stream] == oracle, (
            "the observer must render the whole replacement view even under the "
            f"strict capture policy, got {observed!r}"
        )


def test_bytes_entry_point_accepts_a_text_stdin_input(
    python_builder: cabc.Callable[..., SafeCmd],
) -> None:
    """Text stdin and byte-exact capture compose without a mode conversion."""
    echo = python_builder("-c", _ECHO_STDIN)

    result = asyncio.run(echo.run_bytes(stdin=StdinInput(text="payload")))

    assert result.stdout == b"payload", (
        "text stdin must reach the child encoded, while the reply stays bytes; "
        f"got {result.stdout!r}"
    )


def test_bytes_entry_point_round_trips_binary_stdin(
    python_builder: cabc.Callable[..., SafeCmd],
) -> None:
    """Binary stdin reaches the child unchanged and returns the same way."""
    echo = python_builder("-c", _ECHO_STDIN)

    result = asyncio.run(echo.run_bytes(stdin=StdinInput(data=_FAILING_PAYLOAD)))

    assert result.stdout == _FAILING_PAYLOAD, (
        f"binary stdin must round-trip unchanged, got {result.stdout!r}"
    )


class _BinaryRecordingSink:
    """A presentation sink whose buffer collects the echoed bytes verbatim."""

    def __init__(self) -> None:
        """Start with an empty byte buffer and no text writes."""
        self.buffer = io.BytesIO()
        self.writes: list[str] = []

    def write(self, payload: str) -> int:
        """Record a text write, which the binary fast path must never take."""
        self.writes.append(payload)
        return len(payload)

    def flush(self) -> None:
        """Model the flush call on a text stream."""


class _AsciiOnlySink:
    """A sink that refuses every byte the ASCII codec cannot render."""

    def __init__(self) -> None:
        """Record whether the sink was offered anything at all."""
        self.attempted = False

    def write(self, payload: str) -> int:
        """Reject payloads the ASCII codec cannot represent."""
        self.attempted = True
        payload.encode("ascii")
        return len(payload)

    def flush(self) -> None:
        """Model the flush call on a text stream."""
