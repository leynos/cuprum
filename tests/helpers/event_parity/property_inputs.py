"""Hypothesis strategies and the oracle for the generated parity property.

The property module stays within its line budget by keeping the generators and
the pure expectations here. Nothing in this module touches production code: it
draws a workload, the metadata a line event carries, a hook sequence, a
callback shape, and a chunk split, and hands them to the test as one case.

Every strategy guarantees the shape its class label names, and the test asserts
that shape before asserting behaviour. A generator that stopped producing an
interesting case therefore fails its reachability check rather than leaving the
property vacuously true.
"""

from __future__ import annotations

import typing as typ
from pathlib import Path

from hypothesis import strategies as st

# The boundary characters the drain splits on. Kept in step with
# ``cuprum.unittests._stream_drain_support._LINE_BOUNDARY_CHARACTERS``.
_BOUNDARIES = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"

# A single line's text, excluding the drain's own boundaries so a generated
# line is one line, and the surrogate category because a child writes UTF-8
# bytes and a lone surrogate cannot be encoded. Multi-byte characters are
# mixed in explicitly so a split inside one is reachable.
_ALPHABET = st.one_of(
    st.characters(blacklist_categories=("Cs",)),
    st.sampled_from(("π", "é", "→")),
)
_LINE_TEXT = st.text(
    alphabet=_ALPHABET.filter(lambda character: character not in _BOUNDARIES),
    max_size=20,
)
_TERMINATORS = ("\n", "\r\n")
# The byte a line terminator ends with, the drain's only line boundary.
_NEWLINE_BYTE = ord("\n")
# Printable ASCII for names, so a filter cannot exhaust the budget or bias the
# example mix; the interesting text lives in the drawn lines instead.
_PRINTABLE = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=8,
)
_HOOK_KINDS = ("sync", "async", "awaitable")
_CALLBACK_SHAPES = ("absent", "sync", "awaitable")


class _Case(typ.NamedTuple):
    """One generated workload case.

    Attributes
    ----------
    lines:
        The line texts written, each already terminated or not.
    split:
        Where the payload is split into two chunks, or ``None`` for one.
    hooks:
        One to four hook kinds, drawn from the three single kinds.
    callback:
        The caller callback's shape: ``absent``, ``sync``, or ``awaitable``.
    capture:
        Whether the drain captures.
    echo:
        Whether the drain echoes.
    cwd:
        The working directory the observation reports.
    env:
        The environment overlay the observation reports.
    env_mode:
        The environment policy the observation reports.
    resolved_path:
        The executable binding the observation reports, or ``None``.
    capture_mode:
        The capture mode the observation reports.
    pid:
        The process identifier, or ``None``.
    program:
        The programme name.
    argv:
        The arguments after the programme.
    project:
        The project name.

    """

    lines: tuple[str, ...]
    split: int | None
    hooks: tuple[str, ...]
    callback: str
    capture: bool
    echo: bool
    cwd: str
    env: tuple[tuple[str, str], ...]
    env_mode: str
    resolved_path: str | None
    capture_mode: str
    pid: int | None
    program: str
    argv: tuple[str, ...]
    project: str


@st.composite
def _case(draw: st.DrawFn) -> _Case:
    """Draw one workload, its metadata, and its chunk split.

    Returns
    -------
    _Case
        A generated workload, ready to drive.
    """
    body = draw(st.lists(_LINE_TEXT, min_size=1, max_size=6))
    terminators = [draw(st.sampled_from(_TERMINATORS)) for _ in body]
    if not draw(st.booleans()):
        # Leave the final line unterminated: it must still be emitted.
        terminators[-1] = ""
    lines = tuple(text + end for text, end in zip(body, terminators, strict=True))
    payload = "".join(lines).encode("utf-8")
    split = draw(st.sampled_from(_split_points(payload)))
    hooks = tuple(draw(st.lists(st.sampled_from(_HOOK_KINDS), min_size=1, max_size=4)))
    return _Case(
        lines=lines,
        split=split,
        hooks=hooks,
        callback=draw(st.sampled_from(_CALLBACK_SHAPES)),
        capture=draw(st.booleans()),
        echo=draw(st.booleans()),
        cwd=draw(st.sampled_from(("/prop/workdir", "/other/dir"))),
        env=(("PARITY", draw(st.sampled_from(("prop", "other")))),),
        env_mode=draw(st.sampled_from(("overlay", "replace"))),
        resolved_path=draw(st.one_of(st.none(), st.just("/prop/bin"))),
        capture_mode=draw(st.sampled_from(("text", "bytes"))),
        pid=draw(st.one_of(st.none(), st.integers(0, 2**31 - 1))),
        program=draw(_PRINTABLE),
        argv=draw(st.lists(_PRINTABLE, min_size=0, max_size=3).map(tuple)),
        project=draw(_PRINTABLE),
    )


def _split_points(payload: bytes) -> tuple[int | None, ...]:
    """Return the chunk splits worth drawing, each naming a distinct class.

    Line-gap boundaries, gaps inside a line, and gaps inside a multi-byte
    character are all offered, so each labelled class is common rather than
    something ``find`` has to hunt for. ``None`` is the single-chunk case.

    Returns
    -------
    tuple[int | None, ...]
        Candidate split offsets, always including ``None``.
    """
    boundaries = {0, len(payload)}
    boundaries.update(
        index + 1 for index, byte in enumerate(payload) if byte == _NEWLINE_BYTE
    )
    inside = [index for index in range(1, len(payload)) if index not in boundaries]
    multibyte = [
        index for index in range(1, len(payload)) if _splits_a_character(payload, index)
    ]
    return (None, *sorted(boundaries), *multibyte, *inside)


def chunks(case: _Case) -> tuple[bytes, ...]:
    """Return the chunks to feed the drain.

    An empty chunk reads as end of stream, so a two-chunk split at either end
    collapses to one chunk.

    Returns
    -------
    tuple[bytes, ...]
        One or two chunks.
    """
    payload = "".join(case.lines).encode("utf-8")
    if case.split is not None and 0 < case.split < len(payload):
        return (payload[: case.split], payload[case.split :])
    return (payload,)


def decoded_lines(case: _Case) -> tuple[str, ...]:
    """Return the lines the drain must emit, terminators removed.

    Only a line that carried a terminator, or an unterminated line with text,
    is emitted. A trailing empty string with no terminator is not a line.

    Returns
    -------
    tuple[str, ...]
        The line texts each hook must receive, in write order.
    """
    decoded: list[str] = []
    for line in case.lines:
        if line.endswith("\r\n"):
            decoded.append(line[:-2])
        elif line.endswith("\n"):
            decoded.append(line[:-1])
        elif line:
            decoded.append(line)
    return tuple(decoded)


def expected_fields(case: _Case, line: str) -> dict[str, object]:
    """Build the field dictionary a line event must equal, from the case.

    The oracle constructs the values from the drawn inputs and never calls
    ``emit``, so a drift between the two is a real divergence rather than a
    shared mistake.

    Returns
    -------
    dict[str, object]
        Each field name and the value the line event must carry.
    """
    return {
        "phase": "stdout",
        "program": case.program,
        "argv": (case.program, *case.argv),
        "cwd": Path(case.cwd),
        "env": dict(case.env),
        "env_mode": case.env_mode,
        "resolved_path": case.resolved_path,
        "capture_mode": case.capture_mode,
        "pid": case.pid,
        "line": line,
        "project": case.project,
    }


def classify(case: _Case) -> tuple[str, ...]:
    """Return the classes a drawn case belongs to.

    These are the labels the property reports with ``hypothesis.event``, and
    the reachability check searches for one witness of each.

    Returns
    -------
    tuple[str, ...]
        One label per class the case exhibits.
    """
    labels: list[str] = []
    payload = "".join(case.lines).encode("utf-8")
    split = case.split
    if split is not None and 0 < split < len(payload):
        if _splits_inside_line(payload, split):
            labels.append("split-inside-line")
        if _splits_a_character(payload, split):
            labels.append("split-multibyte")
    if "" in decoded_lines(case):
        labels.append("empty-line")
    if case.lines and not case.lines[-1].endswith("\n"):
        labels.append("no-trailing-newline")
    return (
        *labels,
        f"hook-mix-{len(case.hooks)}",
        f"callback-{case.callback}",
    )


def _splits_inside_line(payload: bytes, split: int) -> bool:
    r"""Whether ``split`` falls between two bytes that are not a line boundary.

    Indexing ``bytes`` yields an ``int``, so the comparison must be against the
    integer newline value; comparing against ``b"\\n"`` is never equal and would
    label every split as inside a line. A split immediately after a newline
    starts a new line, and one immediately before a newline ends the current
    line, so neither is inside a line.

    Returns
    -------
    bool
        ``True`` when neither byte adjacent to the split is the newline.
    """
    return _NEWLINE_BYTE not in {payload[split - 1], payload[split]}


def _splits_a_character(payload: bytes, split: int) -> bool:
    """Whether ``split`` falls inside a multi-byte sequence.

    Returns
    -------
    bool
        ``True`` when the bytes before the split do not decode cleanly on
        their own, which is what a split multi-byte character looks like.
    """
    try:
        payload[:split].decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


__all__ = [
    "_Case",
    "_case",
    "chunks",
    "classify",
    "decoded_lines",
    "expected_fields",
]
