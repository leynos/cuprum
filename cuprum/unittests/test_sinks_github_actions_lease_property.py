"""Property tests for the shared GitHub Actions stop-command lease.

The lease has ordering-dependent invariants: the first open writes the group
and stop command, later opens join without writing, only the final close
resumes interpretation and closes the group, and failure annotations publish in
close order. Named scenario tests document those sequences; these generated
orders check that no bounded permutation breaks them.
"""

from __future__ import annotations

import io
import typing as typ

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cuprum.sinks import (
    GitHubActionsSink,
    SessionOutcome,
    SessionStart,
    TerminalOutcome,
)
from tests.helpers.github_actions_runner_model import GitHubActionsRunner

if typ.TYPE_CHECKING:
    from hypothesis.strategies import DataObject

    from cuprum.sinks.github_actions import GitHubActionsSession

_MAX_SESSIONS = 6


def _patch_tokens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the token source with a deterministic counter."""
    issued: list[str] = []

    def issue() -> str:
        """Return the next deterministic token."""
        issued.append(f"{len(issued) + 1:016x}")
        return issued[-1]

    monkeypatch.setattr("cuprum.sinks.github_actions._new_stop_token", issue)
    return issued


def _open(sink: GitHubActionsSink) -> GitHubActionsSession:
    """Open one forced-active session, asserting activation."""
    session = sink.open_session(SessionStart(label="project: program", argv=()))
    assert session is not None, "a forced sink must return an active session"
    return session


def _success() -> SessionOutcome:
    """Return a successful terminal outcome."""
    return SessionOutcome(TerminalOutcome.EXIT_ZERO, exit_code=0)


def _failure() -> SessionOutcome:
    """Return a failed terminal outcome."""
    return SessionOutcome(TerminalOutcome.EXIT_NONZERO, exit_code=1)


def _runner(text: str) -> GitHubActionsRunner:
    """Interpret a complete log stream as the runner would."""
    runner = GitHubActionsRunner()
    runner.feed(text)
    runner.finish()
    return runner


def _open_all(
    log: io.StringIO,
    count: int,
    issued: list[str],
) -> tuple[list[GitHubActionsSession], str]:
    """Open every session and assert the shared opening frame."""
    sinks = [
        GitHubActionsSink(
            typ.cast("typ.IO[str]", log),
            force=True,
            title=f"s{index}",
        )
        for index in range(count)
    ]
    sessions = [_open(sink) for sink in sinks]
    token = sessions[0].stop_token
    opening = log.getvalue()
    drawn = issued[-count:]

    assert opening.count("::group::") == 1, (
        f"the first open must write one group; got {opening!r}"
    )
    assert opening.count("::stop-commands::") == 1, (
        f"the first open must write one lease; got {opening!r}"
    )
    assert all(session.stop_token == token for session in sessions), (
        f"every session must adopt the shared token; got "
        f"{[session.stop_token for session in sessions]!r}"
    )
    assert all(drawn_token not in opening for drawn_token in drawn[1:]), (
        f"joining sessions must not write their drawn tokens; got {opening!r}"
    )
    return sessions, token


def _close_in_order(
    sessions: list[GitHubActionsSession],
    close_order: tuple[int, ...],
    failures: tuple[bool, ...],
    log: io.StringIO,
) -> None:
    """Close every session, asserting non-final closes write nothing."""
    for position, index in enumerate(close_order):
        before = log.getvalue()
        outcome = _failure() if failures[index] else _success()
        sessions[index].close(outcome)
        if position < len(close_order) - 1:
            assert log.getvalue() == before, (
                f"non-final close {position} must write nothing; got {log.getvalue()!r}"
            )


def _assert_terminal(
    value: str,
    token: str,
    close_order: tuple[int, ...],
    failures: tuple[bool, ...],
) -> None:
    """Assert one release, one endgroup, and annotations in close order."""
    assert value.count(f"::{token}::") == 1, (
        f"the lease must be released exactly once; got {value!r}"
    )
    assert value.count("::endgroup::") == 1, (
        f"the group must be closed exactly once; got {value!r}"
    )

    runner = _runner(value)
    expected_kinds = ["group", "stop", "resume", "endgroup"] + [
        "error" for failed in failures if failed
    ]
    assert runner.kinds == expected_kinds, (
        f"only the final close may resume, and failures must annotate after it; "
        f"got {runner.kinds!r}"
    )
    expected_titles = [f"s{index}" for index in close_order if failures[index]]
    titles = [event.properties.get("title") for event in runner.annotations]
    assert titles == expected_titles, (
        f"annotations must follow close order; got {titles!r}"
    )
    assert not runner.stopped, "the generated sequence must end resumed"


@settings(max_examples=50, deadline=None)
@given(data=st.data())
def test_generated_close_orders_keep_one_lease_and_defer_failures(
    data: DataObject,
) -> None:
    """Every generated open/close order preserves the shared lease contract."""
    count = data.draw(st.integers(min_value=1, max_value=_MAX_SESSIONS))
    close_order = tuple(data.draw(st.permutations(range(count))))
    failures = tuple(
        data.draw(st.lists(st.booleans(), min_size=count, max_size=count)),
    )
    log = io.StringIO()

    with pytest.MonkeyPatch.context() as monkeypatch:
        issued = _patch_tokens(monkeypatch)
        sessions, token = _open_all(log, count, issued)
        _close_in_order(sessions, close_order, failures, log)

    _assert_terminal(log.getvalue(), token, close_order, failures)
