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

_COMMAND_STDOUT = ("alpha", "crlf-line", "", "naïve-Ünïcode", "tail-without-newline")
_COMMAND_STDERR = ("beta-err", "gamma-err")
_FIRST_STDOUT = ("first-stdout",)
_FIRST_STDERR = ("first-err-one", "first-err-two")
_SECOND_STDOUT = ("second-one", "second-crlf", "second-two", "", "second-naïve")
_SECOND_STDERR = ("second-err",)
_CONCURRENT_A = ("a-one", "a-two")
_CONCURRENT_B = ("b-one", "b-two")
_BYTES_STDOUT = ("b-one", "�-raw", "b-tail")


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
    return {
        stream: _stage_stream_lines(subject, stage, stream)
        for stream in ("stdout", "stderr")
    }


# Each subject's per-stage (stdout, stderr) line pairs. One table states every
# stage's two streams so a lookup cannot drift from its sibling. A subject with
# one stage has a single entry; a two-stage subject has two.
_STREAM_LINES: dict[str, tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]] = {
    "command": ((_COMMAND_STDOUT, _COMMAND_STDERR),),
    "lines": ((_COMMAND_STDOUT, _COMMAND_STDERR),),
    "pipeline": ((_FIRST_STDOUT, _FIRST_STDERR), (_SECOND_STDOUT, _SECOND_STDERR)),
    "bytes": ((_BYTES_STDOUT, ()),),
    "concurrent": ((_CONCURRENT_A, ()), (_CONCURRENT_B, ())),
}


def _stage_stream_lines(subject: str, stage: int, stream: str) -> tuple[str, ...]:
    """Return one stage-and-stream's lines from the table.

    Returns
    -------
    tuple[str, ...]
        The lines the child writes to ``stream`` for ``subject`` at ``stage``.

    Raises
    ------
    ValueError
        If ``subject`` is not one this harness runs.
    """
    try:
        stages = _STREAM_LINES[subject]
    except KeyError:
        msg = f"unknown subject: {subject!r}"
        raise ValueError(msg) from None
    stdout, stderr = stages[stage]
    return stdout if stream == "stdout" else stderr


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
    exists before writing any output. That is the rendezvous that makes the
    overlap provable: neither can have finished before the other started.

    The wait is bounded so a peer that never starts fails the cell with a
    message rather than hanging until pytest-timeout.

    Returns
    -------
    str
        The child's ``-c`` script source.
    """
    peer = 1 - stage
    lines = _CONCURRENT_A if stage == 0 else _CONCURRENT_B
    body = "".join(f'_emit(out, b"{line}\\n")\n' for line in lines)
    return (
        _prologue()
        + f"""\
import time
_witness({stage})
deadline = time.monotonic() + 10.0
peer = f"stage-{{{peer}}}.json"
while not os.path.exists(peer):
    if time.monotonic() > deadline:
        raise SystemExit(f"peer {{peer}} never appeared")
    time.sleep(0.01)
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
    "first_stage_script",
    "literal_lines",
    "read_witness",
    "second_stage_script",
    "stage_count",
    "witness_path",
]
