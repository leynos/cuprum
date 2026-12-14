"""Shared payloads, stage sources, and run helpers for the capture scenarios.

Both ``test_bounded_capture.py`` and ``test_head_bounded_capture_behaviour.py``
drive the same two-stage pipeline — a producer that writes a known payload and
a relay that echoes it while announcing its length — so the constants that
describe it and the helpers that build and run it live here. Keeping them in
the test modules would be two copies free to drift into two subtly different
pipelines, which is the failure the tail scenarios already warn against: a
comparison between a head and a tail is only meaningful if both runs used the
*same* payload and bound.

The step decorators themselves stay in each test module. pytest-bdd registers a
step against the module that declares it, and two modules binding the identical
step text to two functions is a duplicate-step error; the shared *values* are
enough to keep the runs identical.
"""

from __future__ import annotations

import typing as typ

from cuprum import ExecutionContext, ScopeConfig, scoped
from cuprum.sh import Pipeline, PipelineResult, RunOutputOptions, SafeCmd
from tests.helpers.catalogue import build_python_catalogue_env

if typ.TYPE_CHECKING:
    from cuprum.capture_policy import CapturedStream

# The payload the producer writes, the bound applied to it, and what follows
# from the two: the tail a bounded capture must retain, the head a head-bounded
# capture must retain, and the count both must report dropped.
PAYLOAD = "abcdefghijklmnop"
PAYLOAD_LEN = len(PAYLOAD)
BOUND = 8
TAIL = PAYLOAD[-BOUND:]
HEAD = PAYLOAD[:BOUND]
DROPPED = PAYLOAD_LEN - BOUND
ANNOUNCEMENT = str(PAYLOAD_LEN)

# The relay's stderr is longer than the bound on purpose: a whole-stream
# assertion needs a case where the whole differs from the tail. The marker is
# the one byte a run would retain if it bounded this stream, and combining it
# with the announcement makes the two values differ in both content and length.
_STDERR_MARKER = "e"
STDERR_LEN = 4 * BOUND

# The producer writes its payload and exits; it neither reads nor reports.
PRODUCER_SOURCE = f"import sys; sys.stdout.write({PAYLOAD!r})"

# Relays stdin to stdout unchanged while announcing the payload's length on
# stderr. Two assertions ride on this: the relayed stdout proves the second
# stage read the whole stream, and the stderr announcement proves a second
# stream's policy ran independently of the first's.
_STDERR_FILLER_COUNT = STDERR_LEN - len(ANNOUNCEMENT)
RELAY_SOURCE = (
    "import sys; data = sys.stdin.read(); "
    "sys.stdout.write(data); "
    f"sys.stderr.write(str(len(data)) + {_STDERR_MARKER!r} * {_STDERR_FILLER_COUNT})"
)

# What the relay's stderr must hold: the announcement followed by the filler, so
# its length is *not* the announcement's. A run that applied the stdout bound
# here would report a tail shorter than the bound, and one that reported only
# the announcement would fail the exact comparison.
STDERR_TEXT = ANNOUNCEMENT + _STDERR_MARKER * (STDERR_LEN - len(ANNOUNCEMENT))

# The consumer of the relay scenario: reports only the number of bytes it read.
# Its whole output is a couple of bytes, far below the bound, so what it reports
# is a measurement of the relay rather than of any policy.
REPORTER_SOURCE = "import sys; sys.stdout.write(str(len(sys.stdin.read())))"


def run_pipeline(
    stages: list[str],
    options: RunOutputOptions,
    *,
    context: ExecutionContext | None = None,
) -> PipelineResult:
    """Build and run *stages* under one catalogue scope, applying *options*.

    ``SafeCmd.__or__`` returns a ``Pipeline`` while the fold starts at a single
    ``SafeCmd``, so the local is typed at the wider union the reassignment
    actually produces and narrowed once the fold is done. The assertion is what
    makes the narrowing honest rather than assumed.

    Parameters
    ----------
    stages : list[str]
        The Python source for each stage, in pipeline order.
    options : RunOutputOptions
        The output behaviour the scenario exercises.
    context : ExecutionContext | None
        Where the run's echo sinks go; ``None`` keeps the default.

    Returns
    -------
    PipelineResult
        The completed run, holding every stage and both streams' captures.
    """
    env = build_python_catalogue_env()
    commands: list[SafeCmd] = [env.builder("-c", source) for source in stages]
    pipeline: SafeCmd | Pipeline = commands[0]
    for command in commands[1:]:
        pipeline |= command
    assert isinstance(pipeline, Pipeline), (
        f"these scenarios run pipelines, so the fold must produce one; got {pipeline!r}"
    )
    with scoped(ScopeConfig(allowlist=frozenset({env.program}))):
        return pipeline.run_sync(output=options, context=context)


def capture(result: PipelineResult, stream: str) -> CapturedStream:
    """Return the single capture record *result* reports for *stream*.

    A run reports exactly one record per captured stream, so a caller asking
    for one is stating a precondition: this asserts the record is present and
    unique rather than returning the first match, because a run that reported
    two records for one stream would be a defect the caller must not paper over.

    Parameters
    ----------
    result : PipelineResult
        The completed run whose ``captures`` this reads.
    stream : str
        The stream name to match, ``"stdout"`` or ``"stderr"``.

    Returns
    -------
    CapturedStream
        The one record whose ``stream`` equals *stream*.
    """
    matching = [record for record in result.captures if record.stream == stream]
    assert len(matching) == 1, (
        f"the run must report exactly one {stream} capture; "
        f"got {list(result.captures)!r}"
    )
    return matching[0]
