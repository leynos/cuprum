"""Text views over the partial output a failed run leaves behind.

A :class:`~cuprum.sh.execution.TimeoutExpired` carries whatever reached the
parent before the deadline, and each of its two fields is independently typed
``str | bytes | None``. A diagnostic that renders that partial output should
read the same way as one built from a completed result, but it must not claim
the run completed: there is no result class here, no completeness, and no
retention decision.

:class:`TextDecoding` names the codec and error policy a projection applies, and
:func:`project_partial_outputs` is the whole of the rest. It applies the
normalization a result's views apply — decode bytes under the policy, pass text
through untouched, preserve ``None`` — and returns
:class:`~cuprum.sh.output_views.OutputStreams` views over the supplied values
and records. It is the same logic rather than a parallel copy, so a rule cannot
drift between a success diagnostic and a timeout diagnostic.

The decode policy is one value here rather than two loose strings because a
timeout diagnostic always chooses the pair together: there is no sensible case
for an encoding without its matching error policy. Keeping them in one object
also keeps the helper's signature to the four things it actually varies — the
two payloads, their provenance, and the policy.
"""

import dataclasses as dc

from cuprum.capture_policy import CapturedStream
from cuprum.sh.output_views import OutputStreams, stream_outputs

__all__ = ["TextDecoding", "project_partial_outputs"]


@dc.dataclass(frozen=True, slots=True)
class TextDecoding:
    """A codec and an error policy, applied together when bytes become text.

    Attributes
    ----------
    encoding:
        Text encoding used to decode a ``bytes`` payload.
    errors:
        Error policy used to decode a ``bytes`` payload. ``"replace"`` renders an
        incomplete multi-byte sequence from a deadline-truncated stream instead
        of raising, which is what a caller handling a timeout usually wants.

    Examples
    --------
    >>> TextDecoding().errors
    'replace'
    """

    encoding: str = "utf-8"
    errors: str = "replace"


# A shared immutable default, so the signature's default is not a fresh call on
# each invocation and the choice cannot drift between callers.
_DEFAULT_DECODING = TextDecoding()


def project_partial_outputs(
    *,
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    captures: tuple[CapturedStream, ...] = (),
    decoding: TextDecoding = _DEFAULT_DECODING,
) -> OutputStreams[str]:
    """Project a partially captured pair into text views.

    For callers that hold two independent payloads rather than a result — most
    usefully the partial output a
    :class:`~cuprum.sh.execution.TimeoutExpired` carries. Each field is accepted
    as its own union, because the exception's two fields are independently typed
    and need not hold the same runtime type: a run can time out with bytes on
    one stream and text on the other, and neither field may be assumed to
    describe the other's mode.

    Nothing is invented. An absent payload stays absent, no completeness is
    claimed about a partial capture, and no
    :class:`~cuprum.sh.results.CommandResult` is built — constructing one would
    report a timed-out run as a settled result and imply the very completeness
    this projection cannot know.

    Parameters
    ----------
    stdout : str | bytes | None
        The partial standard output, in either payload mode.
    stderr : str | bytes | None
        The partial standard error, in either payload mode.
    captures : tuple[CapturedStream, ...], default=()
        Any capture records that describe the partial output. They are attached
        to the views unchanged, exactly as
        :func:`~cuprum.sh.output_views.stream_outputs` attaches them.
    decoding : TextDecoding, default=TextDecoding()
        The codec and error policy used to decode a ``bytes`` payload.

    Returns
    -------
    OutputStreams[str]
        Text views over the supplied partial output and records.

    Raises
    ------
    LookupError
        If a decoded ``bytes`` payload names an unknown encoding, or an error
        handler that a decode failure consults.
    UnicodeDecodeError
        If a ``bytes`` payload cannot be decoded under the policy.

    Examples
    --------
    >>> from cuprum import project_partial_outputs
    >>> views = project_partial_outputs(stdout=b"partial", stderr=None)
    >>> (views.stdout.value, views.stderr.value)
    ('partial', None)
    """  # ruff: ignore[docstring-extraneous-exception] - both exceptions propagate from OutputStreams.as_text
    return stream_outputs(stdout, stderr, captures).as_text(
        encoding=decoding.encoding,
        errors=decoding.errors,
    )
