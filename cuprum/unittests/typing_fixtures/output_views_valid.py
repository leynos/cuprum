"""Static-check fixture for the shared typed output views.

This module is checked by ``ty`` but is never imported or executed. It pins the
typing promises the views make: a text result and a byte result each keep their
own payload type, ``value_or`` accepts and returns that same type, and one
common projection reaches ``OutputStreams[str]`` from either family — including
from a union of the two — without a cast, an ``Any``, or a widened annotation.
"""

from __future__ import annotations

import typing as typ

from cuprum import (
    ECHO,
    BytesCommandResult,
    CapturedResult,
    CommandResult,
    OutputStreams,
    StreamOutput,
    project_partial_outputs,
    sh,
)


def text_result_exposes_text_views() -> None:
    """Carry ``str`` payloads in a default text run's views."""
    result = sh.make(ECHO)().run_sync()
    typ.assert_type(result, CapturedResult)
    typ.assert_type(result.streams, OutputStreams[str])
    typ.assert_type(result.streams.stdout, StreamOutput[str])
    typ.assert_type(result.streams.stdout.value, str | None)
    typ.assert_type(result.streams.stdout.require_value(), str)
    typ.assert_type(result.streams.stdout.value_or(""), str)
    typ.assert_type(result.streams.require_values(), tuple[str, str])


def explicit_options_expose_text_views_too() -> None:
    """Carry the same text view type on the broader ``CommandResult``."""
    result = sh.make(ECHO)().run_sync(output=None)
    typ.assert_type(result, CapturedResult)
    typ.assert_type(result.streams, OutputStreams[str])


def byte_result_exposes_byte_views() -> None:
    """Carry ``bytes`` payloads, not text, in a byte run's views."""
    result = sh.make(ECHO)().run_bytes_sync()
    typ.assert_type(result, BytesCommandResult)
    typ.assert_type(result.streams, OutputStreams[bytes])
    typ.assert_type(result.streams.stdout, StreamOutput[bytes])
    typ.assert_type(result.streams.stdout.value, bytes | None)
    typ.assert_type(result.streams.stdout.require_value(), bytes)
    typ.assert_type(result.streams.stdout.value_or(b""), bytes)
    typ.assert_type(result.streams.require_values(), tuple[bytes, bytes])


def byte_views_project_to_text() -> None:
    """Reach a text view only through an explicit projection."""
    result = sh.make(ECHO)().run_bytes_sync()
    projected = result.streams.as_text(encoding="utf-8", errors="replace")
    typ.assert_type(projected, OutputStreams[str])
    typ.assert_type(projected.stdout.value, str | None)
    typ.assert_type(projected.stdout.require_value(), str)


def text_views_also_project_to_text() -> None:
    """Treat projecting an already-text view as a no-op in the type system."""
    result = sh.make(ECHO)().run_sync()
    projected = result.streams.as_text(encoding="utf-8", errors="replace")
    typ.assert_type(projected, OutputStreams[str])


def a_union_of_both_families_reaches_one_text_view(
    result: CommandResult | BytesCommandResult,
) -> None:
    """Serve an adapter that receives either family through the common projection.

    This is the operation the published adaptation recipe uses. It must accept
    the union directly, with no ``isinstance`` branch, no ``cast``, and no
    ``Any`` in the caller.
    """
    text = result.streams.as_text(encoding="utf-8", errors="replace")
    typ.assert_type(text, OutputStreams[str])
    typ.assert_type(text.stdout.value_or(""), str)
    typ.assert_type(text.stderr.value_or(""), str)
    typ.assert_type(text.require_values(), tuple[str, str])


def captured_results_keep_the_text_view() -> None:
    """Inherit the text view on ``CapturedResult`` rather than redeclaring it."""
    captured: CapturedResult = sh.make(ECHO)().run_sync()
    typ.assert_type(captured.streams, OutputStreams[str])
    typ.assert_type(captured.streams.stdout.value, str | None)


def a_view_can_be_built_from_a_hand_constructed_pair() -> None:
    """Expose the same views on a hand-built result as on a run-produced one."""
    result = CommandResult(ECHO, (), 0, 1, "out", "")
    typ.assert_type(result.streams, OutputStreams[str])
    typ.assert_type(result.streams.stderr.value_or(""), str)


def partial_outputs_project_with_an_independent_union_per_field() -> None:
    """Accept each field's own union, with no shared type, in the timeout helper."""
    views = project_partial_outputs(stdout=b"partial", stderr="text")
    typ.assert_type(views, OutputStreams[str])
    typ.assert_type(views.stdout.value, str | None)


def a_narrowed_payload_keeps_its_specialized_type() -> None:
    """Never widen an ordinary payload to ``str | bytes`` through projection."""
    result = sh.make(ECHO)().run_sync()
    payload: str = result.streams.stdout.value_or("")
    typ.assert_type(payload, str)
