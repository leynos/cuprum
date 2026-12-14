"""Behaviour of the typed output views over text and byte command results.

The views exist so an adapter can read a text result and a byte result through
one set of operations. These cases pin the operations themselves: presence is
distinguished from absence, emptiness is preserved, a default substitutes only
for absence, and text projection decodes retained bytes without pretending to
have captured anything.

Each case is paired with the implementation it rejects. A truthiness check fails
the empty-payload rows, a first-only message fails the both-absent row, and a
projection that swallowed codec errors fails the strict row, so a passing run
is evidence the operation is implemented rather than merely callable.
"""

from __future__ import annotations

import dataclasses as dc
import sys
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cuprum import ECHO, BytesCommandResult, CapturedResult, CommandResult, sh
from cuprum.capture_policy import (
    BoundedCapture,
    CapturedStream,
    CapturePolicyKind,
    FileBackedCapture,
)
from cuprum.sh import RunOutputOptions
from tests.helpers.catalogue import build_python_catalogue_env

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from cuprum.sh import SafeCmd

type _CommandConstructor = cabc.Callable[..., SafeCmd]

_REPLACEMENT = "�"


def _builder() -> _CommandConstructor:
    """Return a builder for the interpreter this suite runs under."""
    return build_python_catalogue_env().builder


def _record(
    stream: str,
    *,
    dropped_bytes: int = 0,
    storage: str = "memory",
    path: pathlib.Path | None = None,
) -> CapturedStream:
    """Return a hand-built capture record for *stream*."""
    return CapturedStream(
        stream=typ.cast("typ.Literal['stdout', 'stderr']", stream),
        policy=CapturePolicyKind.BOUNDED if dropped_bytes else CapturePolicyKind.FULL,
        total_bytes=10,
        dropped_bytes=dropped_bytes,
        storage=typ.cast("typ.Literal['memory', 'file']", storage),
        path=path,
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param("", "", id="empty-text"),
        pytest.param("text", "text", id="non-empty-text"),
    ],
)
def test_a_text_view_reports_its_inline_payload(payload: str, expected: str) -> None:
    """A text view exposes the payload the result already carried."""
    result = CommandResult(ECHO, (), 0, 1, payload, "")

    assert result.streams.stdout.value == expected, (
        "the view must expose the payload unchanged; got "
        f"{result.streams.stdout.value!r}"
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(b"", b"", id="empty-bytes"),
        pytest.param(b"\xff\x00", b"\xff\x00", id="non-utf8-bytes"),
    ],
)
def test_a_byte_view_reports_its_inline_payload(
    payload: bytes, expected: bytes
) -> None:
    """A byte view keeps the child's bytes, including invalid text bytes."""
    result = BytesCommandResult(ECHO, (), 0, 1, payload, b"")

    assert result.streams.stdout.value == expected, (
        f"byte views must never decode; got {result.streams.stdout.value!r}"
    )


@pytest.mark.parametrize(
    "payload", [pytest.param("", id="empty-text"), pytest.param(b"", id="empty-bytes")]
)
def test_require_value_preserves_an_empty_payload(payload: str | bytes) -> None:
    """An empty payload is present, so the checked read returns it unchanged."""
    result = (
        CommandResult(ECHO, (), 0, 1, payload, "")
        if isinstance(payload, str)
        else BytesCommandResult(ECHO, (), 0, 1, payload, b"")
    )

    assert result.streams.stdout.require_value() == payload, (
        "an empty payload must survive the presence check; a truthiness check "
        "would raise here"
    )


@pytest.mark.parametrize(
    ("result", "stream"),
    [
        pytest.param(CommandResult(ECHO, (), 0, 1, None, ""), "stdout", id="text-out"),
        pytest.param(
            BytesCommandResult(ECHO, (), 0, 1, None, b""), "stdout", id="byte-out"
        ),
        pytest.param(CommandResult(ECHO, (), 0, 1, "", None), "stderr", id="text-err"),
        pytest.param(
            BytesCommandResult(ECHO, (), 0, 1, b"", None), "stderr", id="byte-err"
        ),
    ],
)
def test_require_value_refuses_either_absent_stream(
    result: CommandResult | BytesCommandResult, stream: str
) -> None:
    """Either stream's absence raises the documented presence failure.

    A single-stream view does not carry its own name, so it gives the generic
    message; naming every absent stream is `require_values`' job, tested below.
    """
    with pytest.raises(ValueError, match="no inline value"):
        getattr(result.streams, stream).require_value()


@pytest.mark.parametrize(
    ("payloads", "expected"),
    [
        pytest.param(("out", "err"), ("out", "err"), id="both-present"),
        pytest.param(("", ""), ("", ""), id="both-empty"),
        pytest.param(("out", ""), ("out", ""), id="one-empty"),
    ],
)
def test_require_values_returns_both_present_payloads(
    payloads: tuple[str, str], expected: tuple[str, str]
) -> None:
    """The pair read returns both payloads when both are present."""
    result = CommandResult(ECHO, (), 0, 1, *payloads)

    returned = result.streams.require_values()

    assert returned == expected, (
        f"the pair read must return both payloads, got {returned!r}"
    )


@pytest.mark.parametrize(
    ("stdout", "stderr", "named"),
    [
        pytest.param(None, None, "stdout and stderr", id="both-absent"),
        pytest.param("out", None, "stderr", id="stderr-absent"),
        pytest.param(None, "err", "stdout", id="stdout-absent"),
    ],
)
def test_require_values_names_every_absent_stream(
    stdout: str | None, stderr: str | None, named: str
) -> None:
    """The pair read reports all missing stream names, not only the first."""
    result = CommandResult(ECHO, (), 0, 1, stdout, stderr)

    with pytest.raises(ValueError, match="not present inline") as raised:
        result.streams.require_values()

    message = str(raised.value)
    assert named in message, f"the failure must name {named!r}, got {message!r}"
    if named == "stdout and stderr":
        assert "were" in message, (
            "the plural form must be used when both streams are absent; got "
            f"{message!r}"
        )


@pytest.mark.parametrize(
    ("payload", "default", "expected"),
    [
        pytest.param("", "<none>", "", id="empty-is-present"),
        pytest.param("text", "<none>", "text", id="present-wins"),
        pytest.param(None, "<none>", "<none>", id="absent-takes-default"),
    ],
)
def test_value_or_substitutes_only_for_absence(
    payload: str | None, default: str, expected: str
) -> None:
    """The default applies to ``None`` alone; ``""`` is a real payload."""
    result = CommandResult(ECHO, (), 0, 1, payload, "")

    assert result.streams.stdout.value_or(default) == expected, (
        "a falsy-check default would replace an empty payload; got "
        f"{result.streams.stdout.value_or(default)!r}"
    )


def test_value_or_default_keeps_the_payload_type() -> None:
    """A byte view defaults to bytes, never to text."""
    result = BytesCommandResult(ECHO, (), 0, 1, None, b"")

    assert result.streams.stdout.value_or(b"<none>") == b"<none>", (
        "the default must keep the view's payload type"
    )


def test_empty_byte_payload_never_takes_a_non_empty_default() -> None:
    """An empty ``b""`` byte payload is present and wins over a default."""
    result = BytesCommandResult(ECHO, (), 0, 1, b"", None)

    assert result.streams.stdout.value_or(b"fallback") == b"", (
        "b'' is a real payload and must not be replaced by the default"
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param("AéB", "AéB", id="text-passes-through"),
        pytest.param(None, None, id="absence-is-preserved"),
        pytest.param("", "", id="empty-text"),
    ],
)
def test_as_text_preserves_text_and_absence(
    payload: str | None, expected: str | None
) -> None:
    """Text is returned unchanged and ``None`` stays absent."""
    result = CommandResult(ECHO, (), 0, 1, payload, None)

    projected = result.streams.as_text(encoding="utf-8", errors="replace")

    assert projected.stdout.value == expected, (
        f"text projection must preserve {expected!r}, got {projected.stdout.value!r}"
    )


def test_as_text_does_not_consult_the_codec_for_text() -> None:
    """A text payload is never re-encoded, so a bogus codec is not consulted.

    This is the load-bearing distinction the projection exists to keep: text
    parameters cannot reinterpret text that was already decoded. A projection
    that re-encoded would raise ``LookupError`` here.
    """
    result = CapturedResult(ECHO, (), 0, 1, "AéB", "")

    projected = result.streams.as_text(encoding="not-a-real-codec", errors="strict")

    assert projected.stdout.value == "AéB", (
        "text must not be reinterpreted under a second codec"
    )


def test_as_text_decodes_retained_bytes_with_replacement() -> None:
    """Retained bytes decode under the explicit replacement policy."""
    result = BytesCommandResult(ECHO, (), 0, 1, b"A\xc3\xa9B", b"\xff")

    projected = result.streams.as_text(encoding="utf-8", errors="replace")

    assert projected.stdout.value == "AéB", (
        f"valid bytes must decode to their text, got {projected.stdout.value!r}"
    )
    assert projected.stderr.value == _REPLACEMENT, (
        f"invalid bytes must become U+FFFD, got {projected.stderr.value!r}"
    )


def test_as_text_raises_for_strict_decoding_of_invalid_bytes() -> None:
    """A strict policy surfaces the decode failure instead of hiding it."""
    result = BytesCommandResult(ECHO, (), 0, 1, b"\xff", b"")

    with pytest.raises(UnicodeDecodeError):
        result.streams.as_text(encoding="utf-8", errors="strict")


@pytest.mark.parametrize(
    ("payload", "encoding", "errors"),
    [
        pytest.param(b"data", "not-a-real-codec", "replace", id="unknown-codec"),
        # An error handler is consulted only when a decode error occurs, so the
        # payload must be undecodable for the handler name to be validated.
        pytest.param(b"\xff", "utf-8", "not-a-real-handler", id="unknown-handler"),
    ],
)
def test_as_text_validates_the_codec_only_for_bytes(
    payload: bytes, encoding: str, errors: str
) -> None:
    """Codec and handler names are validated exactly when bytes are decoded."""
    bytes_result = BytesCommandResult(ECHO, (), 0, 1, payload, b"")
    with pytest.raises(LookupError):
        bytes_result.streams.as_text(encoding=encoding, errors=errors)

    # The same names are harmless on a text-only view, because no codec is
    # applied to a value that was never encoded.
    text_result = CapturedResult(ECHO, (), 0, 1, "data", "")
    projected = text_result.streams.as_text(encoding=encoding, errors=errors)

    assert projected.stdout.value == "data", (
        "a text-only projection must not consult the codec names"
    )

    # An absent payload decodes nothing either, so the same names are harmless.
    absent = BytesCommandResult(ECHO, (), 0, 1, None, None)
    absent_text = absent.streams.as_text(encoding=encoding, errors=errors)

    assert absent_text.stdout.value is None, (
        "an absent payload must project to absence without consulting the codec"
    )


@pytest.mark.skipif(
    sys.flags.dev_mode or hasattr(sys, "gettotalrefcount"),
    reason="CPython validates handler names eagerly under -X dev or a debug build",
)
def test_an_unknown_handler_is_not_consulted_for_decodable_bytes() -> None:
    """An unused error handler is never looked up, so its name is never checked.

    In a normal run CPython resolves the handler lazily, on the first decode
    error, so decodable bytes decode under an unknown handler. Development mode
    (``-X dev``) and debug builds validate handler names eagerly instead and
    raise ``LookupError``, which is why this case is skipped there; the codec
    name, by contrast, is checked whenever bytes are decoded.
    """
    result = BytesCommandResult(ECHO, (), 0, 1, b"plain ascii", b"")

    projected = result.streams.as_text(encoding="utf-8", errors="not-a-real-handler")

    assert projected.stdout.value == "plain ascii", (
        "decodable bytes must decode without consulting the handler"
    )


def test_as_text_keeps_the_original_capture_record() -> None:
    """Projection changes the payload's representation, not its provenance."""
    record = _record("stdout", dropped_bytes=6)
    result = BytesCommandResult(ECHO, (), 0, 1, b"ghij", None, captures=(record,))

    projected = result.streams.as_text(encoding="utf-8", errors="replace")

    assert projected.stdout.capture is record, (
        "the projected view must carry the original record unchanged"
    )
    assert projected.stdout.capture.dropped_bytes == 6, (
        "decoding must not alter the capture's byte counts"
    )
    assert result.streams.stdout.capture is record, (
        "the original result and its records must remain accessible"
    )


def test_the_documented_byte_tail_divergence_holds() -> None:
    """Decoding a retained tail differs from native bounded text capture.

    Native capture trims forwards to a code point boundary, so the last two
    bytes of ``"AéB"`` become just ``"B"``. Decoding those same two bytes
    instead yields a replacement character followed by ``"B"``. Neither answer
    recovers the discarded lead byte, which is why the projection makes no
    completeness claim and must not be presented as a substitute for text
    capture.
    """
    encoded = "AéB".encode()
    retained_tail = encoded[-2:]

    projected = BytesCommandResult(ECHO, (), 0, 1, retained_tail, None).streams.as_text(
        encoding="utf-8", errors="replace"
    )

    assert projected.stdout.value == f"{_REPLACEMENT}B", (
        f"a decoded byte tail must be {_REPLACEMENT}B, got {projected.stdout.value!r}"
    )

    # The native bounded text capture of the same two-byte bound trims forwards
    # to a code-point boundary and yields a different, shorter string.
    builder = _builder()
    native = builder(
        "-c", f"import sys; sys.stdout.buffer.write({encoded!r})"
    ).run_sync(
        output=RunOutputOptions(
            capture_stdout=BoundedCapture(max_bytes=2), capture_stderr=False
        )
    )

    assert native.stdout == "B", (
        f"native bounded text capture must trim to 'B', got {native.stdout!r}"
    )
    assert native.stdout != projected.stdout.value, (
        "byte projection and native bounded text capture are not interchangeable"
    )


def test_a_bounded_result_keeps_its_provenance_in_the_view() -> None:
    """A present payload does not mean a complete one, and the record says so."""
    builder = _builder()
    result = builder("-c", "import sys; sys.stdout.write('abcdefghij')").run_sync(
        output=RunOutputOptions(
            capture_stdout=BoundedCapture(max_bytes=4), capture_stderr=False
        )
    )

    view = result.streams.stdout

    assert view.value == "ghij", (
        f"the retained tail must be exposed, got {view.value!r}"
    )
    assert view.capture is not None, "a bounded capture must report its record"
    assert view.capture.dropped_bytes == 6, (
        f"the record must keep the drop count, got {view.capture.dropped_bytes}"
    )
    assert view.capture.truncated is True, "the record must report truncation"


def test_a_byte_spill_keeps_its_payload_and_its_file_provenance(
    tmp_path: pathlib.Path,
) -> None:
    """A byte spill reads back inline while still recording file storage."""
    builder = _builder()
    payload = "z" * 512
    result = builder("-c", f"import sys; sys.stdout.write({payload!r})").run_bytes_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=tmp_path, keep_file=False
            ),
            capture_stderr=False,
        )
    )

    view = result.streams.stdout

    assert view.value == payload.encode(), "the read-back bytes must be inline"
    assert view.capture is not None, "a spilled byte stream must report its record"
    assert view.capture.storage == "file", (
        "the payload's presence must not hide where it was kept; got "
        f"{view.capture.storage!r}"
    )


def test_a_file_only_payload_takes_the_explicit_default(
    tmp_path: pathlib.Path,
) -> None:
    """A text spill has no inline payload, and a default hides its location.

    The default is deliberately lossy here: the child wrote a whole stream and
    the record names where it went, so a defaulted scalar must not be read as
    evidence the child produced nothing.
    """
    builder = _builder()
    payload = "z" * 512
    result = builder("-c", f"import sys; sys.stdout.write({payload!r})").run_sync(
        output=RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=8, directory=tmp_path, keep_file=True
            ),
            capture_stderr=False,
        )
    )

    view = result.streams.stdout

    assert view.value is None, f"a text spill must have no payload, got {view.value!r}"
    assert not view.value_or(""), "the explicit default applies to an absent payload"
    assert view.capture is not None, "a text spill must report its record"
    assert view.capture.path is not None, "the record must still name the spill file"
    assert view.capture.path.read_text() == payload, (
        "the file the record names must hold the child's stream"
    )


def test_a_deleted_spill_still_exposes_its_view(tmp_path: pathlib.Path) -> None:
    """An unavailable spill file does not prevent access to value and record."""
    spill = tmp_path / "gone.txt"
    record = _record("stdout", storage="file", path=spill)
    assert not spill.exists(), "the path must be absent before the view is read"
    result = CommandResult(ECHO, (), 0, 1, None, None, captures=(record,))

    view = result.streams.stdout

    assert view.value is None, "an absent payload stays absent"
    assert view.capture is record, "the record is exposed without touching the path"


def test_reading_a_view_performs_no_filesystem_operations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Constructing and reading a view touches no path operation at all.

    A recorded spill file is present on disk, but every filesystem entry point a
    reader might reach is made to fail. Reading the view must still succeed, so
    a stray ``open``, ``stat``, ``exists``, ``read_text``, or ``unlink`` on the
    view path is caught rather than passing silently on an absent file.
    """
    import pathlib

    spill = tmp_path / "spill.bin"
    spill.write_bytes(b"payload")
    record = _record("stdout", storage="file", path=spill)
    result = CommandResult(ECHO, (), 0, 1, None, None, captures=(record,))

    def _forbidden(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Fail any filesystem entry point a view read reaches."""
        pytest.fail("a view read must not touch the filesystem")

    for name in ("open", "stat", "exists", "read_text", "read_bytes", "unlink"):
        monkeypatch.setattr(pathlib.Path, name, _forbidden)

    views = result.streams
    stdout = views.stdout

    assert stdout.value is None, "an absent payload stays absent"
    assert stdout.capture is record, "the record is exposed without touching disk"
    assert views.as_text(encoding="utf-8", errors="replace").stdout.value is None, (
        "projecting an absent payload must not touch disk either"
    )


def test_a_hand_built_result_without_records_still_has_views() -> None:
    """A missing record is reported as absent provenance, not as an error."""
    result = CommandResult(ECHO, (), 0, 1, "out", "")

    assert result.streams.stdout.capture is None, (
        "a result with captures=() must expose no record rather than fail"
    )
    assert result.streams.require_values() == ("out", ""), (
        "payloads remain readable without provenance"
    )


def test_every_stream_gets_the_record_that_names_it() -> None:
    """The record lookup pairs each record with its own stream."""
    stdout_record = _record("stdout", dropped_bytes=2)
    stderr_record = _record("stderr")
    result = CommandResult(
        ECHO,
        (),
        0,
        1,
        "out",
        "err",
        captures=(stdout_record, stderr_record),
    )

    assert result.streams.stdout.capture is stdout_record, (
        "stdout must get the stdout record"
    )
    assert result.streams.stderr.capture is stderr_record, (
        "stderr must get the stderr record"
    )


def test_views_add_no_fields_and_no_state() -> None:
    """The views are properties over existing fields, not new result state."""
    result = CommandResult(ECHO, (), 0, 1, "out", "")

    assert not hasattr(result, "__dict__"), "results must stay slotted"
    assert result.streams == result.streams, (
        "two views over the same result must compare equal"
    )
    declared = {field.name for field in dc.fields(CommandResult)}
    assert declared == {field.name for field in dc.fields(type(result))}, (
        "requesting a view must not add a dataclass field"
    )


def test_reading_a_view_leaves_execution_metadata_unchanged() -> None:
    """Reading views preserves every measurement and the payload fields."""
    record = _record("stdout")
    result = CommandResult(
        ECHO,
        ("argument",),
        7,
        4242,
        "out",
        "err",
        started_at=12.5,
        duration=0.75,
        max_rss_bytes=1024,
        user_cpu_seconds=0.25,
        system_cpu_seconds=0.125,
        resolved_path="/bin/echo",
        captures=(record,),
    )

    before = dc.asdict(result)

    # Exercise every operation, including the projection that builds a new view.
    views = result.streams
    assert views.stdout.require_value() == "out", "the payload must be readable"
    assert views.stdout.value_or("") == "out", "a present payload wins over a default"
    assert views.require_values() == ("out", "err"), "both payloads must be readable"
    assert views.as_text(encoding="utf-8", errors="replace").stdout.value == "out", (
        "the projection must reflect the original payload"
    )

    assert dc.asdict(result) == before, (
        "reading views must not mutate the result's fields"
    )
    assert result.streams.stdout.capture is record, "the record must survive intact"


def test_the_view_types_are_exported_from_both_facades() -> None:
    """The views are public surface with one definition behind both facades."""
    import cuprum as root
    from cuprum.sh import output_views

    for name in ("OutputStreams", "StreamOutput"):
        assert getattr(root, name) is getattr(output_views, name), (
            f"{name} must come from cuprum.sh.output_views through both facades"
        )
        assert name in root.__all__, f"cuprum.__all__ must export {name}"
        assert name in sh.__all__, f"cuprum.sh.__all__ must export {name}"


def test_the_projection_types_are_exported_from_both_facades() -> None:
    """The timeout helper and its decode policy are public from both facades."""
    import cuprum as root
    from cuprum.sh import partial_output_views

    for name in ("TextDecoding", "project_partial_outputs"):
        assert getattr(root, name) is getattr(partial_output_views, name), (
            f"{name} must come from cuprum.sh.partial_output_views through both facades"
        )
        assert name in root.__all__, f"cuprum.__all__ must export {name}"
        assert name in sh.__all__, f"cuprum.sh.__all__ must export {name}"


@given(payload=st.text() | st.none())
def test_property_value_or_matches_an_explicit_none_check(
    payload: str | None,
) -> None:
    """``value_or`` returns the payload exactly when it is present.

    Over any text payload or absence, the operation equals the explicit
    ``None`` check, so it can never replace a real (including empty) payload
    with the default, and never returns ``None`` when a default is given.
    """
    result = CommandResult(ECHO, (), 0, 1, payload, "")
    view = result.streams.stdout
    expected = "" if payload is None else payload

    assert view.value_or("") == expected, (
        f"value_or must match the None check for {payload!r}"
    )


@given(payload=st.binary() | st.none())
def test_property_as_text_preserves_absence_and_decodes_bytes(
    payload: bytes | None,
) -> None:
    """Projection preserves ``None`` and decodes bytes without raising by default.

    Over any byte payload or absence, the text projection is absent exactly
    when the payload is, and otherwise is a string (the default replacement
    policy decodes every byte sequence).
    """
    result = BytesCommandResult(ECHO, (), 0, 1, payload, b"")
    projected = result.streams.stdout.as_text(encoding="utf-8", errors="replace")

    if payload is None:
        assert projected.value is None, "absence must be preserved"
    else:
        assert isinstance(projected.value, str), (
            f"bytes must project to text under replacement, got {projected.value!r}"
        )
