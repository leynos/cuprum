"""Child scripts, the literal lines they write, and command builders.

Every child here is invoked as ``sys.executable -I -c SCRIPT``. ``-I`` isolates
it from ``PYTHON*`` environment variables, so a parent running under
``PYTHONVERBOSE`` cannot inject stderr lines the specification would then have
to explain. Children write bytes through ``sys.stdout.buffer`` so no output
encoding is configured.

Each child's first act is to write ``stage-N.json`` in its working directory:
its own pid, its own ``os.getcwd()``, and the ``PARITY`` value from its own
environment. That witness is how a check relates a pid to a child without
trusting a line the child printed — the only channel that also exists in a
silent cell, where the child's output goes to ``/dev/null``.

The literal lines are the specification's fixed side: what a hook must receive
is exactly these strings, in this order, per (stage, stream). Every line text
occurs in exactly one (stage, stream), which is what lets an event be
attributed without reading the field under test.
"""

from __future__ import annotations

import json
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum.sh import SafeCmd, SafeCmdBuilder
    from tests.helpers.catalogue import PythonCatalogue

# The variable every child reports through its witness file. A non-empty value
# in an event proves the overlay reached the child rather than being dropped on
# the way, and a witness proves it reached the child's own environment.
PARITY_VARIABLE = "PARITY"

# A caller tag the line-iteration subject sets, so a fault can tell a
# ``SafeCmd.lines()`` run from a ``run`` of the same command without branching
# on the cell it was not written for.
LINES_TAG = "event_parity_lines_iterated"
PARITY_VALUE = "parity-observed"

# Where each stage writes its witness. Distinct names per stage, so a cell that
# runs two children never has one overwrite the other's evidence.
WITNESS_TEMPLATE = "stage-{stage}.json"

# The exact text each child writes to each stream, terminators included. One
# table states both a stream's text and, derived once below, its lines, so a
# capture or echo witness can compare the whole text without restating lines. A
# ``bytes`` stream is the child's own bytes; every other stream is decoded text.
_COMMAND_STDOUT_TEXT = "alpha\ncrlf-line\r\n\nnaïve-Ünïcode\ntail-without-newline"
_COMMAND_STDERR_TEXT = "beta-err\ngamma-err\n"
# The first stage writes this before relaying stdin. It is a pipe to the next
# stage, so no parent-side consumer — capture, echo, or callback — sees it.
_FIRST_STDOUT_TEXT = "first-stdout\n"
_FIRST_STDERR_TEXT = "first-err-one\nfirst-err-two\n"
_SECOND_STDOUT_TEXT = "second-one\nsecond-crlf\r\nsecond-two\n\nsecond-naïve\n"
_SECOND_STDERR_TEXT = "second-err\n"
_CONCURRENT_A_TEXT = "a-one\na-two\n"
_CONCURRENT_B_TEXT = "b-one\nb-two\n"
_BYTES_STDOUT_TEXT = b"b-one\n\xff-raw\nb-tail"


def _split_stream_text(text: str) -> tuple[str, ...]:
    r"""Split one stream's text into the line texts its consumer decodes.

    Only ``\\n`` ends a line, and a preceding ``\\r`` is removed with it; a lone
    ``\\r`` therefore stays part of its line. A trailing empty string after the
    final terminator is not a line, because nothing was written after it.

    Returns
    -------
    tuple[str, ...]
        The decoded lines, terminators removed, in write order.
    """
    parts = text.split("\n")
    if not parts[-1]:
        parts.pop()
    return tuple(part.removesuffix("\r") for part in parts)


def literal_lines(subject: str, stage: int) -> dict[str, tuple[str, ...]]:
    """Return the lines each stream of one stage must carry, by stream.

    Parameters
    ----------
    subject:
        The subject's value: ``command``, ``pipeline``, ``lines``, ``bytes``,
        or ``concurrent``.
    stage:
        Zero-based stage index within the subject.

    Returns
    -------
    dict[str, tuple[str, ...]]
        The ``stdout`` and ``stderr`` lines, in write order.
    """
    text = literal_text(subject, stage)
    return {
        stream: _split_stream_text(
            payload.decode("utf-8", errors="replace")
            if isinstance(payload, bytes)
            else payload
        )
        for stream, payload in text.items()
    }


# Each subject's per-stage (stdout, stderr) texts. One table states every
# stage's two streams so a lookup cannot drift from its sibling. A subject with
# one stage has a single entry; a two-stage subject has two.
_STREAM_TEXT: dict[str, tuple[tuple[str | bytes, str | bytes], ...]] = {
    "command": ((_COMMAND_STDOUT_TEXT, _COMMAND_STDERR_TEXT),),
    "lines": ((_COMMAND_STDOUT_TEXT, _COMMAND_STDERR_TEXT),),
    "pipeline": (
        (_FIRST_STDOUT_TEXT, _FIRST_STDERR_TEXT),
        (_SECOND_STDOUT_TEXT, _SECOND_STDERR_TEXT),
    ),
    "bytes": ((_BYTES_STDOUT_TEXT, ""),),
    "concurrent": ((_CONCURRENT_A_TEXT, ""), (_CONCURRENT_B_TEXT, "")),
}


def literal_text(subject: str, stage: int) -> dict[str, str | bytes]:
    """Return the exact text each stream of one stage carries.

    Parameters
    ----------
    subject:
        The subject's value.
    stage:
        Zero-based stage index within the subject.

    Returns
    -------
    dict[str, str | bytes]
        The ``stdout`` and ``stderr`` text, terminators included. A ``bytes``
        stream is the child's own bytes.

    Raises
    ------
    ValueError
        If ``subject`` is not one this harness runs.
    """
    try:
        stdout, stderr = _STREAM_TEXT[subject][stage]
    except KeyError:
        msg = f"unknown subject: {subject!r}"
        raise ValueError(msg) from None
    return {"stdout": stdout, "stderr": stderr}


def consumed_streams(subject: str, stage: int, stages: int) -> tuple[str, ...]:
    """Return the streams of one stage a parent-side consumer reads.

    A pipeline's interior stdout is relayed into the next stage and discarded
    there, so neither capture, echo, nor a callback ever holds those bytes.

    Parameters
    ----------
    subject:
        The subject's value.
    stage:
        Zero-based stage index within the subject.
    stages:
        How many stages the subject runs.

    Returns
    -------
    tuple[str, ...]
        The consumed stream names for this stage.
    """
    if subject == "pipeline" and stage < stages - 1:
        return ("stderr",)
    return ("stdout", "stderr")


def stage_count(subject: str) -> int:
    """Return how many children one subject's cell spawns.

    ``concurrent`` is reported as two because its two commands are attributed
    as two stages even though they are independent runs.

    Returns
    -------
    int
        The number of children the subject spawns.
    """
    return 2 if subject in {"pipeline", "concurrent"} else 1


_WITNESS_PROLOGUE = """\
import json, os, sys
def _witness(stage, extra=None):
    record = {{"pid": os.getpid(), "cwd": os.getcwd(),
              "parity": os.environ.get({variable!r})}}
    if extra:
        record.update(extra)
    with open(f"stage-{{stage}}.json", "w", encoding="utf-8") as handle:
        json.dump(record, handle)
def _emit(stream, payload):
    stream.write(payload)
    stream.flush()
"""


def _prologue() -> str:
    """Return the shared child prologue: witness helper and byte writer.

    Returns
    -------
    str
        The prologue source every child script is prefixed with.
    """
    return _WITNESS_PROLOGUE.format(variable=PARITY_VARIABLE)


def command_script() -> str:
    """Return the single-command child's script."""
    return (
        _prologue()
        + """\
_witness(0)
out = sys.stdout.buffer
err = sys.stderr.buffer
_emit(out, b"alpha\\n")
_emit(out, b"crlf-line\\r\\n")
_emit(out, b"\\n")
_emit(out, "naïve-Ünïcode\\n".encode("utf-8"))
_emit(out, b"tail-without-newline")
_emit(err, b"beta-err\\n")
_emit(err, b"gamma-err\\n")
"""
    )


def first_stage_script() -> str:
    """Return the pipeline's first stage: writes output, then relays stdin."""
    return (
        _prologue()
        + """\
_witness(0)
out = sys.stdout.buffer
err = sys.stderr.buffer
_emit(err, b"first-err-one\\n")
_emit(err, b"first-err-two\\n")
_emit(out, b"first-stdout\\n")
_emit(out, sys.stdin.buffer.read())
"""
    )


def second_stage_script() -> str:
    """Return the pipeline's final stage: drains stdin, then writes its own."""
    return (
        _prologue()
        + """\
_witness(1)
sys.stdin.buffer.read()
out = sys.stdout.buffer
err = sys.stderr.buffer
_emit(out, b"second-one\\n")
_emit(out, b"second-crlf\\r\\n")
_emit(out, b"second-two\\n")
_emit(out, b"\\n")
_emit(out, "second-naïve\\n".encode("utf-8"))
_emit(err, b"second-err\\n")
"""
    )


def concurrent_script(stage: int) -> str:
    """Return one concurrent child's script, which waits for its peer.

    Each child writes its own witness, then waits until the peer's witness
    exists before writing any output. Neither can therefore have finished
    before the other started, which is what makes the overlap provable.

    The wait is a *child* implementation detail and the one explicit exception
    to C9's rule against real-time thresholds: after writing its witness, the
    child sets a deadline 10 seconds later, then loops while the peer's witness
    file is absent, exiting with an error once the deadline has passed and
    sleeping briefly between checks. The existence check runs before the
    deadline check, so a peer whose witness is present at a check lets the
    child proceed even if the deadline has just passed; a missing peer fails
    with a message instead of hanging until pytest-timeout. The witness is
    written before the wait, so a missing peer fails the cell through the
    overlap and output rules rather than passing silently. No test asserts on
    how long the wait took (plan constraint C9; see its note in the ExecPlan).

    Returns
    -------
    str
        The child's ``-c`` script source.
    """
    peer = 1 - stage
    text = _CONCURRENT_A_TEXT if stage == 0 else _CONCURRENT_B_TEXT
    body = f"_emit(out, {text.encode()!r})\n"
    return (
        _prologue()
        + f"""\
import time
_witness({stage})
peer = f"stage-{{{peer}}}.json"
deadline = time.monotonic() + 10.0
while not os.path.exists(peer):
    if time.monotonic() > deadline:
        raise SystemExit(f"peer {{peer}} never appeared")
    time.sleep(0.005)
_witness({stage}, {{"saw_peer": True}})
out = sys.stdout.buffer
{body}"""
    )


def bytes_script() -> str:
    """Return the byte-mode child's script, including an undecodable byte."""
    return (
        _prologue()
        + """\
_witness(0)
out = sys.stdout.buffer
_emit(out, b"b-one\\n")
_emit(out, b"\\xff-raw\\n")
_emit(out, b"b-tail")
"""
    )


def build_interpreter_commands(
    env: PythonCatalogue,
    *scripts: str,
) -> tuple[SafeCmd, ...]:
    """Build one command per script against the allowlisted interpreter.

    Parameters
    ----------
    env:
        The catalogue, allowlisted program, and builder for this interpreter.
    *scripts:
        One ``-c`` script per command.

    Returns
    -------
    tuple[SafeCmd, ...]
        The commands, in script order, all bound to the same catalogue.
    """
    builder: SafeCmdBuilder = env.builder
    return tuple(builder("-I", "-c", script) for script in scripts)


def read_witness(path: Path) -> dict[str, object]:
    """Read one child's witness file.

    Returns
    -------
    dict[str, object]
        The recorded pid, cwd, parity value, and any extra evidence.
    """
    return typ.cast("dict[str, object]", json.loads(path.read_text("utf-8")))


def witness_path(directory: Path, stage: int) -> Path:
    """Return the path one stage's witness file is written to."""
    return directory / WITNESS_TEMPLATE.format(stage=stage)


__all__ = [
    "LINES_TAG",
    "PARITY_VALUE",
    "PARITY_VARIABLE",
    "WITNESS_TEMPLATE",
    "build_interpreter_commands",
    "bytes_script",
    "command_script",
    "concurrent_script",
    "consumed_streams",
    "first_stage_script",
    "literal_lines",
    "literal_text",
    "read_witness",
    "second_stage_script",
    "stage_count",
    "witness_path",
]
