"""Static-check fixture for the shared typed output views.

This module is checked by ``ty`` but is never imported or executed. It pins the
typing promises the views make: a text result and a byte result each keep their
own payload type, ``value_or`` accepts and returns that same type, and one
common projection reaches ``OutputStreams[str]`` from either family — including
from a union of the two — without a cast, an ``Any``, or a widened annotation.

The probes are grouped by contract rather than by entry point, so each function
states one promise and the module reads as a specification. ``_TEXT`` names the
one codec-and-error policy every projection uses, so a change to it cannot leave
one probe silently testing a different policy from the rest.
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

_TEXT = {"encoding": "utf-8", "errors": "replace"}


def text_runs_expose_text_views() -> None:
    """Carry ``str`` payloads in a default run's views, and with ``output=None``.

    The default call and the explicit ``None`` are both typed as
    ``CapturedResult``, so both expose the same text views; folding them into one
    probe keeps that equivalence explicit instead of restating it twice.
    """
    for result in (sh.make(ECHO)().run_sync(), sh.make(ECHO)().run_sync(output=None)):
        typ.assert_type(result, CapturedResult)
        views = result.streams
        typ.assert_type(views, OutputStreams[str])
        typ.assert_type(views.stdout, StreamOutput[str])
        typ.assert_type(views.stdout.value, str | None)
        typ.assert_type(views.stdout.require_value(), str)
        typ.assert_type(views.stdout.value_or(""), str)
        typ.assert_type(views.require_values(), tuple[str, str])


def byte_runs_expose_byte_views() -> None:
    """Carry ``bytes`` payloads, not text, in a byte run's views."""
    result = sh.make(ECHO)().run_bytes_sync()
    typ.assert_type(result, BytesCommandResult)
    views = result.streams
    typ.assert_type(views, OutputStreams[bytes])
    typ.assert_type(views.stdout, StreamOutput[bytes])
    typ.assert_type(views.stdout.value, bytes | None)
    typ.assert_type(views.stdout.require_value(), bytes)
    typ.assert_type(views.stdout.value_or(b""), bytes)
    typ.assert_type(views.require_values(), tuple[bytes, bytes])


def any_family_reaches_one_text_view_through_projection() -> None:
    """Project text and byte views, and a union of both, to ``OutputStreams[str]``.

    This is the operation the published adaptation recipe uses. It must accept
    the union directly, with no ``isinstance`` branch, no ``cast``, and no ``Any``
    in the caller, and projecting an already-text view is a no-op in the type
    system.
    """
    text = sh.make(ECHO)().run_sync().streams.as_text(**_TEXT)
    byte = sh.make(ECHO)().run_bytes_sync().streams.as_text(**_TEXT)

    typ.assert_type(text, OutputStreams[str])
    typ.assert_type(byte, OutputStreams[str])
    typ.assert_type(byte.stdout.value, str | None)
    typ.assert_type(byte.stdout.require_value(), str)


def a_union_of_both_families_projects_without_a_branch(
    result: CommandResult | BytesCommandResult,
) -> None:
    """Serve an adapter that receives either family through the common view."""
    projected = result.streams.as_text(**_TEXT)
    typ.assert_type(projected, OutputStreams[str])
    typ.assert_type(projected.stdout.value_or(""), str)
    typ.assert_type(projected.stderr.value_or(""), str)
    typ.assert_type(projected.require_values(), tuple[str, str])


def captured_and_hand_built_results_keep_the_text_view() -> None:
    """Inherit the text view on ``CapturedResult`` and expose it on a hand-built one."""
    captured: CapturedResult = sh.make(ECHO)().run_sync()
    hand_built = CommandResult(ECHO, (), 0, 1, "out", "")

    typ.assert_type(captured.streams, OutputStreams[str])
    typ.assert_type(captured.streams.stdout.value, str | None)
    typ.assert_type(hand_built.streams, OutputStreams[str])
    typ.assert_type(hand_built.streams.stderr.value_or(""), str)


def partial_outputs_accept_an_independent_union_per_field() -> None:
    """Accept each field's own union, with no shared type, in the timeout helper."""
    views = project_partial_outputs(stdout=b"partial", stderr="text")
    typ.assert_type(views, OutputStreams[str])
    typ.assert_type(views.stdout.value, str | None)


def a_narrowed_payload_keeps_its_specialized_type() -> None:
    """Never widen an ordinary payload to ``str | bytes`` through projection."""
    payload: str = sh.make(ECHO)().run_sync().streams.stdout.value_or("")
    typ.assert_type(payload, str)
