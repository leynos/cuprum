"""Behaviour of the partial-output projection used for timeout diagnostics.

A ``TimeoutExpired`` carries two independently typed fields, each of which may
be text, bytes, or absent. The projection renders both through the same
normalization a result's views apply, so a timeout diagnostic reads like a
success diagnostic — while preserving absence, keeping the exception unchanged,
and building no result that would imply the run completed.

The mixed-mode rows are the point of the helper: a caller must not have to
assume the two fields share a runtime type, and must not have to cast them.
"""

from __future__ import annotations

import pytest

from cuprum import TextDecoding, TimeoutExpired, project_partial_outputs
from cuprum.capture_policy import CapturedStream, CapturePolicyKind

_REPLACEMENT = "�"


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_stdout", "expected_stderr"),
    [
        pytest.param("text out", "text err", "text out", "text err", id="text-both"),
        pytest.param(b"byte out", b"byte err", "byte out", "byte err", id="bytes-both"),
        pytest.param(None, None, None, None, id="absent-both"),
        pytest.param("", b"", "", "", id="empty-both"),
        pytest.param(b"mixed out", "mixed err", "mixed out", "mixed err", id="mixed"),
        pytest.param("out only", None, "out only", None, id="stdout-only"),
        pytest.param(None, b"err only", None, "err only", id="stderr-only"),
    ],
)
def test_projection_preserves_each_field_independently(
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    expected_stdout: str | None,
    expected_stderr: str | None,
) -> None:
    """Each field is projected on its own type, and absence is preserved."""
    views = project_partial_outputs(stdout=stdout, stderr=stderr)

    assert (views.stdout.value, views.stderr.value) == (
        expected_stdout,
        expected_stderr,
    ), "the projection must normalize each field independently"


def test_projection_decodes_undecodable_bytes_by_default() -> None:
    """A deadline-truncated stream renders instead of raising by default.

    A child killed mid-write can leave an incomplete multi-byte sequence, and a
    diagnostic raising while the caller handles the timeout would hide the
    timeout itself. The default policy therefore replaces the orphaned bytes.
    """
    views = project_partial_outputs(stdout=b"cut\xc3", stderr=None)

    assert views.stdout.value == f"cut{_REPLACEMENT}", (
        f"an incomplete sequence must be replaced, got {views.stdout.value!r}"
    )


def test_projection_respects_the_declared_encoding() -> None:
    """The helper decodes with the supplied ``TextDecoding``, not a fixed codec.

    A UTF-16 payload decodes to its own text under ``utf-16`` and to mojibake
    under ``utf-8``; the projection must track the declared codec, so this fails
    if the helper ignores ``decoding.encoding`` and always decodes as UTF-8.
    """
    payload = "héllo".encode("utf-16")  # includes a BOM; only valid as utf-16

    as_utf16 = project_partial_outputs(
        stdout=payload, stderr=None, decoding=TextDecoding(encoding="utf-16")
    )
    as_utf8 = project_partial_outputs(
        stdout=payload, stderr=None, decoding=TextDecoding(encoding="utf-8")
    )

    assert as_utf16.stdout.value == "héllo", (
        f"utf-16 must decode to the original text, got {as_utf16.stdout.value!r}"
    )
    assert as_utf8.stdout.value != "héllo", (
        "a utf-8 projection of utf-16 bytes must differ, proving the codec is used"
    )


def test_projection_surfaces_a_strict_decode_failure() -> None:
    """An explicit strict policy reports the failure rather than hiding it."""
    with pytest.raises(UnicodeDecodeError):
        project_partial_outputs(
            stdout=b"cut\xc3",
            stderr=None,
            decoding=TextDecoding(errors="strict"),
        )


def test_projection_attaches_supplied_provenance() -> None:
    """Any records the caller holds travel with the projected views."""
    record = CapturedStream(
        stream="stderr",
        policy=CapturePolicyKind.BOUNDED,
        total_bytes=99,
        dropped_bytes=50,
    )

    views = project_partial_outputs(stdout=None, stderr=b"tail", captures=(record,))

    assert views.stderr.capture is record, (
        "the projected view must carry the supplied record unchanged"
    )
    assert views.stdout.capture is None, "a stream with no record has no provenance"


def test_projection_keeps_the_timeout_exception_unchanged() -> None:
    """Projecting a timeout's fields neither mutates nor replaces it."""
    error = TimeoutExpired(cmd=("python", "-c", "pass"), timeout=0.5, output=b"p")
    error.stderr = "e"

    views = project_partial_outputs(stdout=error.output, stderr=error.stderr)

    assert (views.stdout.value, views.stderr.value) == ("p", "e"), (
        "the projected values must be the exception's own partial output"
    )
    assert error.output == b"p", (
        "the exception's output field must be left exactly as it was"
    )
    assert error.stderr == "e", (
        "the exception's stderr field must be left exactly as it was"
    )
    assert isinstance(error, TimeoutError), (
        "the exception must keep its place in the standard hierarchy"
    )


def test_projection_records_no_capture_claim_of_its_own() -> None:
    """A projection without records invents no completeness and no provenance."""
    views = project_partial_outputs(stdout=b"partial", stderr=None)

    assert views.stdout.capture is None, (
        "no capture record may be fabricated for partial output"
    )
    assert views.stdout.value == "partial", "the partial payload is still readable"
