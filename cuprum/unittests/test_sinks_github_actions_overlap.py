"""Regression tests for overlapping grouped GitHub Actions sessions.

The runner keeps one stop-commands state per step command processor, shared
by its stdout and stderr, so two sessions that frame runs into one destination
must share one lease. These tests drive
the adapter over a shared text destination and interpret the resulting stream
with :class:`tests.helpers.github_actions_runner_model.GitHubActionsRunner`,
which models the runner's line parser and lease state. Asserting through that
model is the point: hostile child output can sit inside the stream and still
never be interpreted.
"""

from __future__ import annotations

import asyncio
import io
import threading
import time
import typing as typ

import pytest

from cuprum._sink_lifecycle import _SinkBracket
from cuprum.sinks import (
    GitHubActionsSink,
    SessionOutcome,
    SessionStart,
    TerminalOutcome,
)
from cuprum.sinks import _github_actions_lease as lease_module
from tests.helpers.github_actions_frames import stop_tokens
from tests.helpers.github_actions_runner_model import GitHubActionsRunner

if typ.TYPE_CHECKING:
    from cuprum.sinks.github_actions import GitHubActionsSession

_HOSTILE_B = "::error title=forged::from-b\n::endgroup::\n"


@pytest.fixture
def distinct_tokens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Issue a distinct deterministic stop token for every session."""
    issued: list[str] = []

    def issue() -> str:
        """Return the next deterministic token."""
        issued.append(f"{len(issued) + 1:016x}")
        return issued[-1]

    monkeypatch.setattr("cuprum.sinks.github_actions._new_stop_token", issue)
    return issued


def _sink(
    log: typ.IO[str],
    *,
    title: str | None = None,
    emit_group: bool = True,
) -> GitHubActionsSink:
    """Build a forced sink over *log* with the settings these tests vary."""
    return GitHubActionsSink(
        log,
        force=True,
        title=title,
        emit_group=emit_group,
    )


def _open(sink: GitHubActionsSink) -> GitHubActionsSession:
    """Open one forced-active session, asserting activation."""
    session = sink.open_session(SessionStart(label="project: program", argv=()))
    assert session is not None, "a forced sink must return an active session"
    return session


def _runner(text: str) -> GitHubActionsRunner:
    """Interpret a complete log stream as the runner would."""
    runner = GitHubActionsRunner()
    runner.feed(text)
    runner.finish()
    return runner


def _success() -> SessionOutcome:
    """Return a successful terminal outcome."""
    return SessionOutcome(TerminalOutcome.EXIT_ZERO, exit_code=0)


def _failure() -> SessionOutcome:
    """Return a failed terminal outcome."""
    return SessionOutcome(TerminalOutcome.EXIT_NONZERO, exit_code=1)


def test_overlapping_sessions_share_one_lease_until_the_last_close(
    distinct_tokens: list[str],
) -> None:
    """A close while another session is active must not resume interpretation."""
    log = io.StringIO()
    sink = _sink(log)
    first = _open(sink)
    second = _open(sink)

    assert second.stop_token == first.stop_token, (
        "a joining session must adopt the active lease token"
    )
    opening = log.getvalue()
    assert opening.count("::group::") == 1, (
        f"an overlapping session must not open a second group; got {opening!r}"
    )
    assert opening.count("::stop-commands::") == 1, (
        f"an overlapping session must not write a second lease; got {opening!r}"
    )
    assert distinct_tokens[1] not in opening, (
        f"the joining session's drawn token must never be written; got {opening!r}"
    )

    first.close(_success())
    assert log.getvalue() == opening, (
        f"a non-final close must write nothing; got {log.getvalue()!r}"
    )
    log.write(_HOSTILE_B)
    second.close(_success())

    runner = _runner(log.getvalue())
    assert runner.kinds == ["group", "stop", "resume", "endgroup"], (
        f"only the final close may resume and close the group; got {runner.kinds!r}"
    )
    assert _HOSTILE_B.splitlines()[0] in runner.inert_lines, (
        "hostile output after the first close must stay inert; "
        f"got {runner.inert_lines!r}"
    )
    assert runner.kinds[-2:] == ["resume", "endgroup"], (
        f"the release must precede the group close; got {runner.kinds!r}"
    )
    assert not runner.stopped, "the final state must be resumed"


def test_reverse_close_order_defers_annotations_in_close_order() -> None:
    """The final holder publishes every deferred annotation after the release."""
    log = io.StringIO()
    first = _open(_sink(log, title="first"))
    second = _open(_sink(log, title="second"))

    second.close(_failure())
    first.close(_failure())

    runner = _runner(log.getvalue())
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
        "error",
    ], f"both failures must annotate once after the release; got {runner.kinds!r}"
    titles = [event.properties.get("title") for event in runner.annotations]
    assert titles == ["second", "first"], (
        f"annotations must follow close order; got {titles!r}"
    )
    assert first.stop_token == second.stop_token, (
        "both sessions must report the shared lease token"
    )


def test_first_close_failure_annotates_once_after_the_last_close() -> None:
    """A failed non-final close defers its annotation until the lease ends."""
    log = io.StringIO()
    first = _open(_sink(log, title="first"))
    second = _open(_sink(log, title="second"))

    first.close(_failure())
    assert "::error" not in log.getvalue(), (
        f"an annotation inside the lease must be deferred; got {log.getvalue()!r}"
    )
    second.close(_success())

    runner = _runner(log.getvalue())
    assert runner.kinds == ["group", "stop", "resume", "endgroup", "error"], (
        f"the deferred annotation must follow the release; got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "first",
    ], "the deferred annotation must name its own session"


def test_sequential_reuse_opens_a_fresh_lease_and_annotation() -> None:
    """Sequential grouped runs keep independent groups, tokens, and annotations."""
    log = io.StringIO()
    sink = _sink(log, title="sequential")
    first = _open(sink)
    first.close(_success())
    second = _open(sink)
    second.close(_failure())

    runner = _runner(log.getvalue())
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "group",
        "stop",
        "resume",
        "endgroup",
        "error",
    ], f"each sequential run must frame itself; got {runner.kinds!r}"
    assert first.stop_token != second.stop_token, (
        "a fresh lease must draw a fresh token"
    )
    assert len(stop_tokens(log.getvalue().encode())) == 2, (
        f"each run must write exactly one lease; got {log.getvalue()!r}"
    )


def test_distinct_destinations_keep_independent_leases() -> None:
    """Sessions on separate destination objects do not share a lease."""
    log_a = io.StringIO()
    log_b = io.StringIO()
    first = _open(_sink(log_a))
    second = _open(_sink(log_b))

    assert first.stop_token != second.stop_token, (
        "distinct destinations must keep independent tokens"
    )
    first.close(_success())
    second.close(_success())

    for name, text in (("a", log_a.getvalue()), ("b", log_b.getvalue())):
        runner = _runner(text)
        assert runner.kinds == ["group", "stop", "resume", "endgroup"], (
            f"destination {name} must frame independently; got {runner.kinds!r}"
        )


def test_annotation_only_failure_defers_behind_an_active_lease() -> None:
    """An annotation-only session waits for an active grouped lease."""
    log = io.StringIO()
    grouped = _open(_sink(log, title="group"))
    annotating = _open(_sink(log, emit_group=False, title="annotation"))

    annotating.close(_failure())
    assert "::error" not in log.getvalue(), (
        f"the annotation must wait for the lease release; got {log.getvalue()!r}"
    )
    grouped.close(_success())

    runner = _runner(log.getvalue())
    assert runner.kinds == ["group", "stop", "resume", "endgroup", "error"], (
        f"the deferred annotation must follow the release; got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "annotation",
    ], "the annotation must keep its own title"


def test_annotation_only_failure_without_a_lease_is_immediate() -> None:
    """Without an active lease the annotation is published at once."""
    log = io.StringIO()
    annotating = _open(_sink(log, emit_group=False, title="annotation"))

    annotating.close(_failure())

    runner = _runner(log.getvalue())
    assert runner.kinds == ["error"], (
        "an unshielded annotation must be interpreted immediately; "
        f"got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "annotation",
    ], "the immediate annotation must keep its title"


class _RecordingLog:
    """Record writes and flushes, optionally failing one flush."""

    def __init__(self, *, fail_flush_number: int | None = None) -> None:
        """Start with no events and the configured failure point."""
        self.events: list[tuple[str, str]] = []
        self._flushes = 0
        self._fail_flush_number = fail_flush_number

    def write(self, text: str, /) -> int:
        """Record one write and report its length."""
        self.events.append(("write", text))
        return len(text)

    def flush(self) -> None:
        """Record one flush, or raise at the configured failure point."""
        self._flushes += 1
        if self._flushes == self._fail_flush_number:
            raise BrokenPipeError
        self.events.append(("flush", ""))


def test_opening_write_failure_retires_the_lease(
    distinct_tokens: list[str],
) -> None:
    """A failed opening block must not leave a lease a later session can join."""
    log = _RecordingLog(fail_flush_number=1)
    sink = _sink(typ.cast("typ.IO[str]", log))

    with pytest.raises(BrokenPipeError):
        _open(sink)

    session = _open(sink)
    assert session.stop_token == distinct_tokens[1], (
        f"a fresh session must open a fresh lease, not join the failed one; "
        f"got {session.stop_token!r}"
    )
    session.close(_success())

    groups = [text for event, text in log.events if text.startswith("::group::")]
    stops = [text for event, text in log.events if text.startswith("::stop-commands::")]
    assert len(groups) == 2, (
        f"the failed opening and the fresh lease must each write a group; "
        f"got {groups!r}"
    )
    assert len(stops) == 2, (
        f"the failed opening and the fresh lease must each write a stop command; "
        f"got {stops!r}"
    )

    stream = "".join(text for event, text in log.events if event == "write")
    runner = _runner(stream)
    assert runner.stopped, (
        "if the failed stop command reached the runner, the destination must "
        "stay shielded rather than resume on a token it cannot verify"
    )
    assert runner.stop_token == distinct_tokens[0], (
        f"the lost token must remain the active lease; got {runner.stop_token!r}"
    )


def test_final_release_failure_retires_the_lease_and_drops_annotations(
    distinct_tokens: list[str],
) -> None:
    """A failed final release must not leave a joinable lease behind."""
    log = _RecordingLog(fail_flush_number=2)
    sink = _sink(typ.cast("typ.IO[str]", log))
    first = _open(sink)
    second = _open(sink)
    first.close(_failure())

    with pytest.raises(BrokenPipeError):
        second.close(_failure())
    events_after_failure = list(log.events)
    second.close(_failure())
    assert log.events == events_after_failure, (
        f"a failed close must still leave the session closed; got {log.events!r}"
    )

    writes_after_open = [text for _, text in log.events]
    annotation_writes = [
        text for text in writes_after_open if text.startswith("::error")
    ]
    assert not annotation_writes, (
        f"a failed release must drop deferred annotations; got {annotation_writes!r}"
    )

    fresh = _open(sink)
    assert fresh.stop_token == distinct_tokens[2], (
        f"a later session must open a fresh lease; got {fresh.stop_token!r}"
    )
    fresh.close(_success())


def test_annotation_flush_failure_after_release_retires_the_lease() -> None:
    """A failed deferred annotation must retire the lease and drop the rest."""
    log = _RecordingLog(fail_flush_number=3)
    sink = _sink(typ.cast("typ.IO[str]", log), title="first")
    first = _open(sink)
    second = _open(_sink(typ.cast("typ.IO[str]", log), title="second"))
    first.close(_failure())
    with pytest.raises(BrokenPipeError):
        second.close(_failure())

    errors = [text for text in (event[1] for event in log.events) if "::error" in text]
    assert len(errors) == 1, (
        f"only the annotation whose flush failed may be attempted; got {errors!r}"
    )

    fresh = _open(sink)
    fresh.close(_success())


class _GatedLog:
    """Block the first write of one selected frame until released."""

    def __init__(self) -> None:
        """Start with no events and no blocked frame."""
        self.events: list[str] = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self._block_text: str | None = None
        self._lock = threading.Lock()

    def block_on(self, text: str) -> None:
        """Select the frame write that blocks."""
        self._block_text = text

    def write(self, text: str, /) -> int:
        """Record one write, blocking first on the selected frame."""
        if text == self._block_text and not self.blocked.is_set():
            self.blocked.set()
            if not self.release.wait(timeout=10.0):
                raise TimeoutError
        with self._lock:
            self.events.append(text)
        if text == "::endgroup::\n":
            self.completed.set()
        return len(text)

    def flush(self) -> None:
        """Match the writable text-sink contract."""


class _SignalLog(io.StringIO):
    """Signal when an annotation frame is written."""

    def __init__(self) -> None:
        """Start with no annotation signal."""
        super().__init__()
        self.annotation_written = threading.Event()

    def write(self, text: str, /) -> int:
        """Record the write and signal an annotation frame."""
        written = super().write(text)
        if text.startswith("::error "):
            self.annotation_written.set()
        return written


class _LoopDependentLog:
    """Block one frame until the event loop runs a callback."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        """Record the loop that must progress before the blocked write returns."""
        self._loop = loop
        self._block_text: str | None = None
        self.entered = threading.Event()
        self._release = threading.Event()

    def block_on(self, text: str) -> None:
        """Select the frame write that waits for the event loop."""
        self._block_text = text

    def write(self, text: str, /) -> int:
        """Block the selected frame until the loop can run its callback."""
        if text == self._block_text and not self.entered.is_set():
            self.entered.set()
            self._loop.call_soon_threadsafe(self._release.set)
            if not self._release.wait(timeout=10.0):
                raise TimeoutError
        return len(text)

    def flush(self) -> None:
        """Match the writable text-sink contract."""


def test_open_times_out_behind_an_event_loop_dependent_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled final frame cannot block the event loop indefinitely."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )

    async def scenario() -> None:
        """Close behind a loop-dependent write, then open from the loop."""
        loop = asyncio.get_running_loop()
        log = _LoopDependentLog(loop)
        sink = _sink(typ.cast("typ.IO[str]", log))
        first = _open(sink)
        log.block_on(f"::{first.stop_token}::\n")
        errors: list[BaseException] = []

        def close_first() -> None:
            try:
                first.close(_success())
            except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
                errors.append(error)

        closer = threading.Thread(target=close_first, name="closer")
        closer.start()
        deadline = time.monotonic() + 5.0
        while not log.entered.is_set():
            assert time.monotonic() < deadline, (
                "the final close must reach the blocking frame"
            )
            log.entered.wait(0.001)

        with pytest.raises(TimeoutError):
            _open(sink)

        # The loop is free again, so the close's callback can release its write.
        await asyncio.sleep(0.01)
        await asyncio.to_thread(closer.join, 5.0)
        assert not closer.is_alive(), "the close must finish once the loop runs"
        assert not errors, f"the close must not fail; got {errors!r}"

        replacement = _open(sink)
        replacement.close(_success())

    asyncio.run(scenario())


def test_cross_thread_close_serializes_with_a_concurrent_open() -> None:
    """A close holding the destination lease delays a concurrent new lease."""
    log = _GatedLog()
    sink = _sink(typ.cast("typ.IO[str]", log))
    first = _open(sink)
    second = _open(sink)
    second.close(_success())
    log.block_on(f"::{first.stop_token}::\n")

    errors: list[BaseException] = []

    def close_first() -> None:
        """Close the first session, recording any failure."""
        try:
            first.close(_success())
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    opened: list[GitHubActionsSession] = []

    def open_third() -> None:
        """Open a third session, recording any failure."""
        try:
            opened.append(_open(sink))
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    closer = threading.Thread(target=close_first, name="closer")
    opener = threading.Thread(target=open_third, name="opener")
    try:
        closer.start()
        assert log.blocked.wait(timeout=5.0), (
            "the final close must be blocked inside its release write"
        )
        opener.start()
        opener.join(timeout=0.2)
        assert opener.is_alive(), (
            "the concurrent open must wait for the final close to release the lease"
        )
    finally:
        log.release.set()
        closer.join(timeout=5.0)
        opener.join(timeout=5.0)
    assert not errors, f"the coordinated threads must not fail; got {errors!r}"
    assert not closer.is_alive(), "the closing thread must finish within the join"
    assert not opener.is_alive(), "the opening thread must finish within the join"

    third = opened[0]
    third.close(_success())
    runner = _runner("".join(log.events))
    assert runner.kinds == [
        "group",
        "stop",
        "resume",
        "endgroup",
        "group",
        "stop",
        "resume",
        "endgroup",
    ], f"the two leases must frame completely and in order; got {runner.kinds!r}"


class _PausedRelease:
    """Pause a grouped release while it holds the destination lock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install a validate hook that waits for the test's release."""
        self.entered = threading.Event()
        self.release = threading.Event()
        self._original = lease_module._StopCommandLeases._validate_release
        monkeypatch.setattr(
            lease_module._StopCommandLeases,
            "_validate_release",
            staticmethod(self._validate),
        )

    def _validate(self, entry: lease_module._DestinationLease) -> None:
        """Signal entry, wait for the test, then run the real validation.

        Raises
        ------
        TimeoutError
            If the test does not release the paused holder.
        """
        self.entered.set()
        if not self.release.wait(timeout=5.0):
            msg = "the test did not release the paused holder"
            raise TimeoutError(msg)
        self._original(entry)


def _close_in_thread(
    session: GitHubActionsSession,
    outcome: SessionOutcome,
    errors: list[BaseException],
    name: str,
) -> threading.Thread:
    """Build a thread that closes *session*, recording any failure."""

    def close() -> None:
        """Close the session, recording any failure."""
        try:
            session.close(outcome)
        except BaseException as error:  # ruff: ignore[blind-except] - surfaced below
            errors.append(error)

    return threading.Thread(target=close, name=name)


def _assert_paused_release(value: str, token: str) -> None:
    """Assert one release, one endgroup, and annotations in close order."""
    assert value.count(f"::{token}::") == 1, (
        f"the shared lease must be released exactly once; got {value!r}"
    )
    assert value.count("::endgroup::") == 1, (
        f"the group must be closed exactly once; got {value!r}"
    )
    runner = _runner(value)
    expected = ["group", "stop", "resume", "endgroup", "error", "error"]
    assert runner.kinds == expected, (
        f"both deferred annotations must publish after the release; "
        f"got {runner.kinds!r}"
    )
    titles = [event.properties.get("title") for event in runner.annotations]
    assert titles == ["first", "second"], (
        f"annotations must follow close order; got {titles!r}"
    )
    assert not runner.stopped, "the final state must be resumed"


def test_close_waits_for_a_paused_holder_and_publishes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grouped close keeps its holder share while another close holds the lock."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = io.StringIO()
    first = _open(_sink(log, title="first"))
    second = _open(_sink(log, title="second"))
    pause = _PausedRelease(monkeypatch)
    holder_errors: list[BaseException] = []
    waiter_errors: list[BaseException] = []
    holder = _close_in_thread(first, _failure(), holder_errors, "holder")
    waiter = _close_in_thread(second, _failure(), waiter_errors, "waiter")
    try:
        holder.start()
        assert pause.entered.wait(timeout=5.0), (
            "the first close must pause while holding the destination lock"
        )
        waiter.start()
        waiter.join(timeout=0.2)
        assert waiter.is_alive(), "the waiting close must not abandon its holder share"
    finally:
        pause.release.set()
        holder.join(timeout=5.0)
        waiter.join(timeout=5.0)
    assert not holder_errors, f"the first close must not fail; got {holder_errors!r}"
    assert not waiter_errors, f"the second close must not fail; got {waiter_errors!r}"
    assert not holder.is_alive(), "the holding thread must finish within the join"
    assert not waiter.is_alive(), "the waiting thread must finish within the join"

    _assert_paused_release(log.getvalue(), first.stop_token)


def test_annotation_only_close_retries_after_a_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contended annotation is retried off-thread, not lost."""
    monkeypatch.setattr(
        "cuprum.sinks._github_actions_lease._LEASE_ACQUIRE_TIMEOUT_S",
        0.05,
    )
    log = _SignalLog()
    grouped = _open(_sink(log, title="group"))
    annotating = _open(_sink(log, emit_group=False, title="annotation"))
    pause = _PausedRelease(monkeypatch)
    errors: list[BaseException] = []
    holder = _close_in_thread(grouped, _success(), errors, "holder")
    try:
        holder.start()
        assert pause.entered.wait(timeout=5.0), (
            "the grouped close must pause while holding the destination lock"
        )
        annotating.close(_failure())
    finally:
        pause.release.set()
        holder.join(timeout=5.0)
    assert not errors, f"the grouped close must not fail; got {errors!r}"
    assert not holder.is_alive(), "the grouped close must finish within the join"
    assert log.annotation_written.wait(timeout=5.0), (
        "the retried annotation must be published"
    )

    runner = _runner(log.getvalue())
    assert runner.kinds == ["group", "stop", "resume", "endgroup", "error"], (
        f"the retried annotation must follow the release; got {runner.kinds!r}"
    )
    assert [event.properties.get("title") for event in runner.annotations] == [
        "annotation",
    ], "the retried annotation must keep its title"


def test_bounded_delivery_close_finishes_after_its_grace() -> None:
    """A bounded close returns at the grace and later releases the lease."""
    log = _GatedLog()
    session = _open(_sink(typ.cast("typ.IO[str]", log)))
    log.block_on(f"::{session.stop_token}::\n")
    bracket = _SinkBracket(
        session=session,
        bounded_delivery=True,
        delivery_grace_s=0.05,
    )

    started = time.monotonic()
    bracket.close_bounded(outcome=_success())
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, (
        f"the bounded close must return at the grace; waited {elapsed:.3f}s"
    )
    assert log.blocked.wait(timeout=1.0), (
        "the daemon close must reach the blocked terminal frame"
    )
    assert not log.completed.is_set(), (
        "the terminal frame must still be blocked at the grace"
    )
    log.release.set()
    assert log.completed.wait(timeout=5.0), (
        "the daemon close must finish after the frame is released"
    )
    runner = _runner("".join(log.events))
    assert runner.kinds == ["group", "stop", "resume", "endgroup"], (
        f"the lease must release exactly once after the grace; got {runner.kinds!r}"
    )
    assert bracket.session is None, "the bracket must have taken its session"
