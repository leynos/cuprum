"""Typed, non-owning views over a command result's captured output.

A text run and a byte run report the same facts in payload fields whose types
differ, so an adapter handling both had to branch on the concrete result class to
read either stream. This module gives both families one vocabulary for the four
things such an adapter asks: what is inline, is it present, what should I use if
it is not, and what does it look like as text.

The views add nothing to a result and take nothing from one. They are built on
demand from the payload values and the capture records the result already
holds, so accessing :attr:`cuprum.sh.results.CommandResult.streams` performs no
allocation of a second payload buffer, no file access, and no cleanup. Reading a
view therefore cannot change a result's equality, its layout, or the lifetime of
a spill file.

Two distinctions are load-bearing and neither is inferable from a payload. A
capture record is *provenance*, not proof of capture: a hand-built result may
carry a payload with ``captures=()``, an uncaptured stream contributes no record
at all, and a recorded path does not guarantee a readable file. And these are
*inline* operations: a present value says the payload reached this result, not
that the whole stream was retained. A bounded capture is present and short, a
spilling text capture is absent with its text at a path, and a spilling byte
capture is present with ``storage == "file"`` beside it.

``as_text`` decodes the bytes currently retained: it cannot recreate a native
text run after truncation, recover original bytes from a string, or re-apply a
codec to text. See :meth:`StreamOutput.as_text`, and
:func:`cuprum.sh.partial_output_views.project_partial_outputs` for the same
normalization applied to independently typed payloads.
"""

import dataclasses as dc
import typing as typ

from cuprum.capture_policy import CapturedStream, CaptureStreamName

__all__ = [
    "OutputStreams",
    "StreamOutput",
    "stream_outputs",
]

type _Payload = str | bytes
"""The payload types a result's inline output can carry."""


def _capture_for(
    stream: typ.Literal["stdout", "stderr"],
    captures: tuple[CapturedStream, ...],
) -> CapturedStream | None:
    """Return the record describing *stream*, or ``None`` when there is none.

    Returns
    -------
    CapturedStream | None
        The record whose ``stream`` is *stream*, or ``None``. A result reports
        at most one record per stream, and a miss means no record was reported
        rather than that capture was disabled.
    """
    return next(
        (record for record in captures if record.stream == stream),
        None,
    )


@dc.dataclass(frozen=True, slots=True)
class StreamOutput[T: _Payload]:
    """One stream's inline payload and its capture provenance.

    Read one from a result through
    :attr:`cuprum.sh.results.CommandResult.streams` or
    :attr:`cuprum.sh.byte_results.BytesCommandResult.streams`, or build a pair
    with :func:`stream_outputs`. The type parameter is the payload mode: ``str``
    for a text run's view and ``bytes`` for a byte run's.

    Attributes
    ----------
    value:
        The stream's inline payload, or ``None`` when none is inline. An empty
        captured stream is ``""`` or ``b""``, which is present. ``None`` does
        not say *why* it is absent: capture may have been disabled, a text-mode
        spill may have moved the bytes to a file, or a hand-built result may
        simply carry no payload.
    capture:
        The capture record this result reported for the stream, or ``None`` when
        it reported none. See :class:`cuprum.capture_policy.CapturedStream` for
        the fields, and note that its path is a locator, not a guarantee that
        the file still exists.
    stream:
        Which stream this view describes, so a :meth:`require_value` failure
        can name it; a view built by :func:`stream_outputs` sets it.

    Examples
    --------
    >>> from cuprum import ECHO, CommandResult
    >>> result = CommandResult(ECHO, (), 0, 1, "out", "")
    >>> result.streams.stdout.require_value()
    'out'
    """

    value: T | None = None
    capture: CapturedStream | None = None
    stream: CaptureStreamName = "stdout"

    def require_value(self) -> T:
        """Return the inline value, refusing an absent one.

        The check is on presence alone: an empty payload is a payload the child
        produced and is returned unchanged. Nothing is read from a file and no
        judgement is made about whether the payload is complete.

        Returns
        -------
        T
            The inline payload.

        Raises
        ------
        ValueError
            If no payload is inline. The message names the stream, so a
            diagnostic can say which one was missing.

        Examples
        --------
        >>> from cuprum import ECHO, CommandResult
        >>> CommandResult(ECHO, (), 0, 1, "", "").streams.stdout.require_value()
        ''
        """
        value = self.value
        if value is None:
            msg = (
                f"{self.stream} has no inline value to require; check its "
                "`capture` record, and request capture with "
                "RunOutputOptions(capture=True) if none was asked for"
            )
            raise ValueError(msg)
        return value

    def value_or(self, default: T) -> T:
        """Return the inline value, substituting *default* only when absent.

        The substitution is exactly the ``None`` check, so a captured empty
        stream is returned as the empty payload rather than as *default*. That
        makes the operation deliberately lossy in the other direction: a
        text-mode spill reports ``None`` and takes *default* even though the
        child wrote bytes and the record names where they went. The returned
        scalar therefore cannot be read as evidence that the child produced
        nothing; consult :attr:`capture` when that distinction matters.

        Parameters
        ----------
        default : T
            The payload to return when :attr:`value` is ``None``. It is the same
            payload type, so a text view cannot default to ``bytes``.

        Returns
        -------
        T
            The inline payload, or *default*.

        Examples
        --------
        >>> from cuprum import ECHO, CommandResult
        >>> CommandResult(ECHO, (), 0, 1, "", None).streams.stderr.value_or("<none>")
        '<none>'
        """
        value = self.value
        return default if value is None else value

    def as_text(
        self, *, encoding: str = "utf-8", errors: str = "replace"
    ) -> "StreamOutput[str]":
        """Project the inline payload into a text view.

        A ``bytes`` payload is decoded with the named codec and error policy. A
        ``str`` payload is returned unchanged: text parameters cannot reinterpret
        text that was already decoded, so *encoding* and *errors* are not
        consulted for it at all. ``None`` stays ``None``.

        The projection decodes the bytes the run retains, which is not the same
        guarantee as native bounded text capture. Native capture trims a byte
        tail forwards to a code point boundary before decoding, so of the last
        two bytes of ``"AéB".encode("utf-8")`` it drops the stray continuation
        byte and keeps ``"B"``; decoding those same two bytes here with
        ``errors="replace"`` yields ``"�B"`` instead. Neither answer restores
        bytes the bound discarded, and the two differ. The returned view's
        :attr:`capture` is the *original* record, so its byte counts and storage
        describe the capture rather than this decoding.

        The codec name is validated whenever a ``bytes`` payload is decoded. An
        error-handler name is consulted only when a decode actually fails, so an
        unknown handler escapes notice on decodable bytes; Python also validates
        handler names up front in development mode and debug builds. A text-only
        or absent stream consults neither, so it succeeds even when *encoding*
        names an unknown codec.

        Parameters
        ----------
        encoding : str, default="utf-8"
            Text encoding used to decode a ``bytes`` payload.
        errors : str, default="replace"
            Error policy used to decode a ``bytes`` payload; the default keeps an
            undecodable child stream from raising.

        Returns
        -------
        StreamOutput[str]
            A text view over the same capture record, with the payload decoded
            when it was bytes and preserved when it was text or absent.

        Raises
        ------
        LookupError
            If a decoded ``bytes`` payload names an unknown encoding, or an error
            handler that a decode failure consults.
        UnicodeDecodeError
            If a ``bytes`` payload cannot be decoded under *errors*.

        Examples
        --------
        >>> from cuprum import ECHO, CommandResult
        >>> result = CommandResult(ECHO, (), 0, 1, "already text", None)
        >>> result.streams.as_text(encoding="utf-8", errors="replace").stdout.value
        'already text'
        """  # ruff: ignore[docstring-extraneous-exception] - LookupError and UnicodeDecodeError propagate from bytes.decode
        value = self.value
        if not isinstance(value, bytes):
            # ``str`` and ``None`` pass through; a text view never consults the codec.
            return StreamOutput(value=value, capture=self.capture, stream=self.stream)
        return StreamOutput(
            value=value.decode(encoding, errors),
            capture=self.capture,
            stream=self.stream,
        )


@dc.dataclass(frozen=True, slots=True)
class OutputStreams[T: _Payload]:
    """Both of a command result's streams, as one typed view.

    Read one from a result's ``streams`` property. The type parameter is the
    payload mode of the result that produced it, so a text result yields
    ``OutputStreams[str]`` and a byte result yields ``OutputStreams[bytes]``.
    A union of the two result types reaches a single ``OutputStreams[str]``
    through :meth:`as_text`, which is what lets one adapter consume both
    without a cast.

    Attributes
    ----------
    stdout:
        The standard-output view.
    stderr:
        The standard-error view.

    Examples
    --------
    >>> from cuprum import ECHO, CommandResult
    >>> result = CommandResult(ECHO, (), 0, 1, "out", "err")
    >>> (result.streams.stdout.value, result.streams.stderr.value)
    ('out', 'err')
    """

    stdout: StreamOutput[T]
    stderr: StreamOutput[T]

    def require_values(self) -> tuple[T, T]:
        """Return both inline payloads, refusing any that is absent.

        Both streams are checked before anything is raised, so the failure names
        every unavailable stream rather than only the first. Presence alone is
        checked: empty payloads are present, and neither file access nor a
        completeness claim is involved.

        Returns
        -------
        tuple[T, T]
            The stdout and stderr payloads, in that order.

        Raises
        ------
        ValueError
            If either payload is absent. The message names each missing stream,
            joined with ``and``.

        Examples
        --------
        >>> from cuprum import ECHO, CommandResult
        >>> CommandResult(ECHO, (), 0, 1, "out", "").streams.require_values()
        ('out', '')
        """
        missing = [
            name for name in ("stdout", "stderr") if getattr(self, name).value is None
        ]
        if missing:
            joined = " and ".join(missing)
            was_were = "were" if len(missing) > 1 else "was"
            msg = (
                f"{joined} {was_were} not present inline; check each stream's "
                "`capture` record, or request capture with "
                "RunOutputOptions(capture=True)"
            )
            raise ValueError(msg)
        return (
            self.stdout.require_value(),
            self.stderr.require_value(),
        )

    def as_text(
        self, *, encoding: str = "utf-8", errors: str = "replace"
    ) -> "OutputStreams[str]":
        """Project both streams into text views.

        Each stream is projected independently by
        :meth:`StreamOutput.as_text`, so a text payload passes through
        untouched, a byte payload is decoded with *encoding* and *errors*, and an
        absent payload stays absent. See that method for what the projection can
        and cannot claim, including the divergence from native bounded text
        capture.

        Parameters
        ----------
        encoding : str, default="utf-8"
            Text encoding used to decode each ``bytes`` payload.
        errors : str, default="replace"
            Error policy used to decode each ``bytes`` payload.

        Returns
        -------
        OutputStreams[str]
            Both streams as text views over their original capture records.

        Raises
        ------
        LookupError
            If a decoded ``bytes`` payload names an unknown encoding, or an error
            handler that a decode failure consults.
        UnicodeDecodeError
            If a ``bytes`` payload cannot be decoded under *errors*.

        Examples
        --------
        >>> from cuprum import ECHO, BytesCommandResult
        >>> views = BytesCommandResult(ECHO, (), 0, 1, b"out", None).streams
        >>> text = views.as_text(encoding="utf-8", errors="replace")
        >>> (text.stdout.value, text.stderr.value)
        ('out', None)
        """  # ruff: ignore[docstring-extraneous-exception] - both exceptions propagate from each stream's as_text
        return OutputStreams(
            stdout=self.stdout.as_text(encoding=encoding, errors=errors),
            stderr=self.stderr.as_text(encoding=encoding, errors=errors),
        )


def stream_outputs[T: _Payload](
    stdout: T | None,
    stderr: T | None,
    captures: tuple[CapturedStream, ...] = (),
) -> OutputStreams[T]:
    """Build a view over one result's payload pair and capture records.

    The one constructor both result families use, so the lookup that pairs a
    record with its stream cannot drift between them. Nothing is copied,
    opened, or validated: the payloads are referenced and the records are
    searched by stream name.

    Parameters
    ----------
    stdout : T | None
        The result's standard-output payload.
    stderr : T | None
        The result's standard-error payload.
    captures : tuple[CapturedStream, ...], default=()
        The records the result reported, in stdout-then-stderr order. A stream
        with no record gets ``capture=None``.

    Returns
    -------
    OutputStreams[T]
        A view over the supplied values and records.

    Examples
    --------
    >>> from cuprum import ECHO, CommandResult
    >>> from cuprum.sh.output_views import stream_outputs
    >>> result = CommandResult(ECHO, (), 0, 1, "out", "err")
    >>> stream_outputs(result.stdout, result.stderr).stderr.value
    'err'
    """
    return OutputStreams(
        stdout=StreamOutput(
            value=stdout,
            capture=_capture_for("stdout", captures),
            stream="stdout",
        ),
        stderr=StreamOutput(
            value=stderr,
            capture=_capture_for("stderr", captures),
            stream="stderr",
        ),
    )
