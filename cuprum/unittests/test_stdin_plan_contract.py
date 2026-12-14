"""The resolved stdin plan, its spawn value, and its pipe ownership agree.

One resolved plan decides three things that must never disagree: the value the
spawn layer hands the child, the streams named in the pipe-ownership set, and
whether a writer task is started. The behavioural suites in
:mod:`cuprum.unittests.test_stdin_default_eof` establish the child-side view of
each case; this module establishes the *agreement* between the three, which is
the property a later edit is most likely to break silently.

Each case builds its plan through the production resolvers
:func:`~cuprum.sh.execution._resolve_stdin_source` and
:func:`~cuprum._stdio_plan._resolve_stdin_plan`, not by constructing the plan
dataclass, so the test would fail if a resolver started choosing a different
plan for the same caller input. The expected spawn value and pipe set are
asserted independently, so a plan that mapped to the wrong descriptor, or named
itself in ``pipes`` when it owns no pipe, fails here.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum._constants import STDIN_STREAM
from cuprum._stdio_ownership import _stdin_stdio
from cuprum._stdio_plan import _resolve_stdio, _ResolvedStdio
from cuprum.sh import RunOutputOptions, StdinInput, StdinStream, StdioTarget
from cuprum.sh.execution import ExecutionContext, _resolve_stdin_source

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _EmptyProducer:
    """An async iterable that yields nothing, for the producer plan."""

    def __aiter__(self) -> cabc.AsyncIterator[bytes]:
        """Return this producer as its own iterator."""
        return self

    async def __anext__(self) -> bytes:
        """Stop at once, so the producer contributes no chunks."""
        raise StopAsyncIteration


class _PlanCase:
    """One caller configuration and the spawn value it must produce."""

    def __init__(
        self,
        name: str,
        *,
        stdin: StdinInput | StdinStream | None,
        output: RunOutputOptions | None,
        expected_stdin: int | None,
        owns_pipe: bool,
    ) -> None:
        """Record the caller input and the spawn value it must produce."""
        self.name = name
        self.stdin = stdin
        self.output = output
        self.expected_stdin = expected_stdin
        self.owns_pipe = owns_pipe

    def stdio(self) -> _ResolvedStdio:
        """Resolve the whole stdio bundle exactly as a run would."""
        context = ExecutionContext()
        resolved = _resolve_stdin_source(self.stdin, context)
        return _resolve_stdio(resolved, self.output or RunOutputOptions())

    def spawn_value(self) -> int | None:
        """Return what the spawn mapping would hand the child for stdin."""
        return _stdin_stdio(self.stdio().stdin)


_CASES = [
    _PlanCase(
        "omitted",
        stdin=None,
        output=None,
        expected_stdin=asyncio.subprocess.DEVNULL,
        owns_pipe=False,
    ),
    _PlanCase(
        "explicit-inherit",
        stdin=None,
        output=RunOutputOptions(stdin=StdioTarget.inherit()),
        expected_stdin=None,
        owns_pipe=False,
    ),
    _PlanCase(
        "payload",
        stdin=StdinInput(text="payload"),
        output=None,
        expected_stdin=asyncio.subprocess.PIPE,
        owns_pipe=True,
    ),
    _PlanCase(
        "producer",
        stdin=StdinStream(chunks=_EmptyProducer()),
        output=None,
        expected_stdin=asyncio.subprocess.PIPE,
        owns_pipe=True,
    ),
    _PlanCase(
        "explicit-pipe",
        stdin=None,
        output=RunOutputOptions(stdin=StdioTarget.pipe()),
        expected_stdin=asyncio.subprocess.PIPE,
        owns_pipe=True,
    ),
]


@pytest.mark.parametrize("case", _CASES, ids=[case.name for case in _CASES])
def test_spawn_value_matches_the_caller_intention(case: _PlanCase) -> None:
    """Each configuration maps to the child-side stream its contract names."""
    assert case.spawn_value() == case.expected_stdin, (
        f"{case.name} must hand the child {case.expected_stdin!r}, got "
        f"{case.spawn_value()!r}"
    )


@pytest.mark.parametrize("case", _CASES, ids=[case.name for case in _CASES])
def test_pipe_ownership_matches_the_spawn_value(case: _PlanCase) -> None:
    """A stream is in ``pipes`` exactly when the child was handed a real pipe."""
    owns_stdin_pipe = STDIN_STREAM in case.stdio().pipes
    assert owns_stdin_pipe == case.owns_pipe, (
        f"{case.name} owns_stdin_pipe={owns_stdin_pipe} but its contract says "
        f"{case.owns_pipe}; a plan that names a pipe it does not own would "
        "start a writer or attach a reader to nothing"
    )
    assert owns_stdin_pipe == (case.spawn_value() is asyncio.subprocess.PIPE), (
        f"{case.name} disagrees with itself: pipes={owns_stdin_pipe} but its "
        f"spawn value is {case.spawn_value()!r}"
    )
