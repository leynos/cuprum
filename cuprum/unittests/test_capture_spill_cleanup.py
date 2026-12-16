"""Whether a run removes the spill file it owns, on every way a run can end.

A spill file is the only capture artefact that outlives the process that made
it, so every case here has to establish that there *was* a file before it can
say anything about removal. Two things do that. The obvious one is the record
the run returns, which names the path; the timeout and cancellation routes
return no record at all, so for those a capture hook witnesses the spill
directly, at the transition, by snapshotting the directory the policy chose.

That witness is never vacuous: the hook fires from inside the spill itself, so
a snapshot exists only if the child really crossed the threshold and the
accumulator really wrote a file. A run that stays under its threshold is
covered too, as the negative control, because a witness that fired on every
run would witness nothing.

The invariant is the same on all four routes: a run with ``keep_file=False``
leaves nothing behind in the directory its policy named. Kept-file outcomes
are exercised separately, including success, timeout, and cancellation.
"""

from __future__ import annotations

import asyncio
import threading
import time
import typing as typ

import pytest

from cuprum import TimeoutExpired
from cuprum.capture_observation import observe_capture
from cuprum.unittests._capture_spill_run_support import (
    _RUN_TIMEOUT_S,
    _SPILL_THEN_BLOCK,
    _SPILL_THEN_EXIT,
    _UNDER_THRESHOLD,
    _await_witness,
    _builder,
    _directory_is_clean,
    _only_spill,
    _options,
    _reported_path,
)
from cuprum.unittests._capture_witness_support import _SpillWitness

if typ.TYPE_CHECKING:
    import pathlib

# How long a case waits for its worker thread to reach a patched gate. A gate
# that never fires, or a task that ends before reaching one, would otherwise
# leave the case waiting on an unpassed event until the suite's own timeout.
_GATE_WINDOW_S = 10.0


async def _await_gate(
    reached: threading.Event,
    task: asyncio.Future[typ.Any],
    *,
    context: str,
) -> None:
    """Wait for a worker thread to reach *reached*, bounded and fail-fast.

    A task that finishes before the gate is reached means the arrangement no
    longer exercises the window it claims to, so this fails rather than waiting
    out the window. The wait itself is bounded for the same reason: a gate the
    patched worker never reaches is a broken arrangement, not a slow host.

    Parameters
    ----------
    reached:
        The event the patched worker sets when it reaches the gate.
    task:
        The case's task, observed so an early exit is reported at once.
    context:
        A description of the gate, used in both failure messages.

    Raises
    ------
    AssertionError
        If the task ends before reaching the gate, or the gate is not reached
        within the case's window.
    """
    deadline = time.monotonic() + _GATE_WINDOW_S
    while not reached.is_set():
        if task.done():
            await asyncio.gather(task, return_exceptions=True)
            msg = f"{context}: the task ended before reaching its gate"
            raise AssertionError(msg)
        if time.monotonic() >= deadline:
            msg = f"{context}: the worker did not reach its gate in {_GATE_WINDOW_S}s"
            raise AssertionError(msg)
        await asyncio.to_thread(reached.wait, 0.05)


def test_a_successful_run_removes_its_spill_file_before_returning_the_result(
    tmp_path: pathlib.Path,
) -> None:
    """A completed run hands back a record for a file it has already removed.

    This is the lifetime the implementation settles on: the path a caller
    receives is a locator for what was captured, not a claim that the file is
    still there, and a long-lived process collecting results accumulates no
    files with them. The witness pins that the file existed, because a run
    whose spill had silently failed would satisfy the removal assertion for
    the wrong reason.
    """
    witness = _SpillWitness(tmp_path)
    with observe_capture(witness):
        result = _builder()("-c", _SPILL_THEN_EXIT.format(code=0)).run_sync(
            output=_options(tmp_path)
        )
    witnessed = witness.awaited()

    record = _only_spill(result.captures)
    path = _reported_path(record)
    assert path.name in witnessed, (
        f"the witness saw {witnessed} but the record names {path.name}"
    )
    assert not path.exists(), (
        f"the run must remove the file it reported at {path} before returning"
    )
    assert record.owned is True, (
        "the record described the file as owned, so this run was the one meant "
        "to remove it"
    )
    _directory_is_clean(tmp_path, outcome="a successful run")


@pytest.mark.parametrize("exit_code", [1, 3, 127])
def test_a_non_zero_exit_still_removes_the_spill_file(
    tmp_path: pathlib.Path,
    exit_code: int,
) -> None:
    """A failing child's exit status is no reason to leak the parent's disk.

    Nothing in the cleanup path may branch on the exit code, so the run that
    failed must be exactly as tidy as the one that succeeded. The code is
    carried through the message rather than inspected, which is what keeps
    each row a statement about the same invariant rather than three cases
    pretending to differ.
    """
    witness = _SpillWitness(tmp_path)
    with observe_capture(witness):
        result = _builder()("-c", _SPILL_THEN_EXIT.format(code=exit_code)).run_sync(
            output=_options(tmp_path)
        )
    witnessed = witness.awaited()

    assert result.exit_code == exit_code, "the child's status must reach the caller"
    path = _reported_path(_only_spill(result.captures))
    assert path.name in witnessed, (
        f"the witness saw {witnessed} but the record names {path.name}"
    )
    assert not path.exists(), (
        f"exit status {exit_code} must not leave its spill file behind"
    )
    _directory_is_clean(tmp_path, outcome=f"a run exiting with {exit_code}")


def test_a_timed_out_run_removes_the_spill_file_it_never_reported(
    tmp_path: pathlib.Path,
) -> None:
    """The deadline route removes the file it has no record left to carry.

    A timeout raises rather than returning, so nothing hands the path to the
    caller and the run's own teardown is the only thing that can unlink it.
    That makes this the route where the cleanup obligation on the accumulator
    is load-bearing rather than merely consistent, and the spill is witnessed
    through the capture hook because no result exists to name it.
    """
    witness = _SpillWitness(tmp_path)

    # The observer is entered first so the window it watches covers the whole
    # time the child runs, not merely the time after the deadline has already
    # fired. The deadline's own exception is still what ends the block.
    with observe_capture(witness), pytest.raises(TimeoutExpired) as expired:
        _builder()("-c", _SPILL_THEN_BLOCK).run_sync(
            timeout=_RUN_TIMEOUT_S,
            output=_options(tmp_path),
        )

    witnessed = witness.awaited()
    assert witnessed, "the spill must have been seen before the deadline fired"
    assert expired.value.output is None, (
        "text mode reports a spilled capture as absent, not as text"
    )
    _directory_is_clean(tmp_path, outcome="a timed-out run")


def test_an_externally_cancelled_run_removes_the_spill_file(
    tmp_path: pathlib.Path,
) -> None:
    """Cancellation is not an excuse to leave the parent's file behind.

    A caller cancelling mid-run unwinds through the same reconciliation every
    other route uses, so the file goes with it. The cancellation is issued only
    once the spill has been witnessed, so the case cannot pass by cancelling a
    run that had not created anything yet.
    """

    async def cancelled_run() -> None:
        """Spill, wait for the witness, then cancel the run from outside."""
        witness = _SpillWitness(tmp_path)
        with observe_capture(witness):
            run = asyncio.create_task(
                _builder()("-c", _SPILL_THEN_BLOCK).run(
                    timeout=300,
                    output=_options(tmp_path),
                )
            )
            await _await_witness(witness)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run

    asyncio.run(cancelled_run())

    _directory_is_clean(tmp_path, outcome="a cancelled run")


def test_a_stream_under_its_threshold_is_not_a_witnessed_spill(
    tmp_path: pathlib.Path,
) -> None:
    """The negative control: no crossing, no spill, and therefore no witness.

    Without this the module could not claim its witness discriminates. A run
    that never reaches the threshold must leave the directory empty *and* fire
    no spill event, so 'nothing there afterwards' is a statement about a spill
    that happened rather than about one that never did.
    """
    witness = _SpillWitness(tmp_path)
    with observe_capture(witness):
        result = _builder()("-c", _UNDER_THRESHOLD).run_sync(output=_options(tmp_path))

    assert not witness.snapshots, (
        f"a stream within its threshold must not spill; got {witness.snapshots!r}"
    )
    assert not witness.categories, (
        "a memory-backed capture must emit no storage event; "
        f"got {witness.categories!r}"
    )
    record = _only_spill(result.captures)
    assert record.storage == "memory", "no spill means the capture stayed on the heap"
    assert record.total_bytes == len("tiny"), (
        "the captured byte count must match the child output"
    )
    _directory_is_clean(tmp_path, outcome="a run under its spill threshold")


def test_two_runs_into_one_directory_leave_nothing_behind(
    tmp_path: pathlib.Path,
) -> None:
    """Each run removes its own spill file and leaves every other file alone.

    The handle is per-capture state, so two runs sharing a spill directory must
    not let one run's cleanup reach across to the other's file — and after both
    have finished the directory must be empty either way. The bystander file is
    what makes this case catch a cleanup implemented as 'remove everything in
    the directory', which an empty-directory check alone cannot see and which
    would pass every single-run test above.
    """
    bystander = tmp_path / "not-a-spill"
    bystander.write_bytes(b"keep me")

    first = _SpillWitness(tmp_path)
    with observe_capture(first):
        first_result = _builder()("-c", _SPILL_THEN_EXIT.format(code=0)).run_sync(
            output=_options(tmp_path)
        )
    first_path = _reported_path(_only_spill(first_result.captures))

    # Between the runs only the bystander exists: the second run's spill has
    # not happened yet, so this assertion confirms the first run removed its
    # own file rather than the second run removing both.
    assert list(tmp_path.iterdir()) == [bystander], (
        f"the first run must remove its file before the second starts; {first_path}"
    )

    second = _SpillWitness(tmp_path)
    with observe_capture(second):
        second_result = _builder()("-c", _SPILL_THEN_EXIT.format(code=0)).run_sync(
            output=_options(tmp_path)
        )
    second_path = _reported_path(_only_spill(second_result.captures))

    assert second_path != first_path, "two spills must not share a file"
    assert second_path.name in second.awaited(), (
        f"the witness must have seen the second run's file {second_path.name}"
    )
    assert bystander.read_bytes() == b"keep me", (
        "a run's cleanup must not reach a file it did not create"
    )
    bystander.unlink()
    _directory_is_clean(tmp_path, outcome="two runs sharing a spill directory")


def test_a_released_accumulator_ignores_a_chunk_after_its_spill(
    tmp_path: pathlib.Path,
) -> None:
    """A chunk delivered after release must not reach the closed spill file.

    The abandonment sweep closes the handle and marks the accumulator released
    while a cancellation-resistant reader can still deliver one more chunk.
    That chunk must be dropped: appending it would write to a closed file, and
    the ValueError that raises would escape into the reader that delivered it
    rather than staying with the run that was already reporting its timeout.
    """
    from cuprum._capture_accumulators import build_accumulator
    from cuprum._capture_decode import _DecodeSettings
    from cuprum.capture_policy import FileBackedCapture

    policy = FileBackedCapture(spill_threshold_bytes=8, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)

    async def run_case() -> None:
        """Prime a spill, release the accumulator, then deliver one chunk."""
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"over-the-threshold")
        assert await asyncio.to_thread(lambda: list(tmp_path.iterdir())), (
            "the capture must have spilled before it is released"
        )
        await sink.cleanup()
        # The released accumulator must swallow this quietly. A ValueError from
        # writing the closed file would surface here as the test's own failure.
        await sink.absorb(b"late-chunk")

    asyncio.run(run_case())


def test_a_spill_published_after_release_leaves_nothing_behind(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spill whose create outlives the release must clean its own file up.

    The abandonment sweep can run while `_spill` is still waiting on the file
    create, so the sweep finds no handle to close. The handle published
    afterwards would then have no owner at all: the file would stay open and on
    disk after the caller had already received its timeout. The publishing path
    must therefore close and unlink a spill it finds already released.
    """
    import cuprum._capture_spill_io as spill_io
    from cuprum._capture_accumulators import build_accumulator
    from cuprum._capture_decode import _DecodeSettings
    from cuprum.capture_policy import FileBackedCapture

    policy = FileBackedCapture(spill_threshold_bytes=4, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    real_create = spill_io._create_spill
    entered = threading.Event()
    resume = threading.Event()

    def gated_create(directory: pathlib.Path | str | None) -> typ.IO[bytes]:
        """Hold the first create until the case has released the accumulator."""
        entered.set()
        resume.wait()
        return real_create(directory)

    monkeypatch.setattr(spill_io, "_create_spill", gated_create)

    async def run_case() -> list[str]:
        """Release the accumulator while its first spill is being created."""
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        spilling = asyncio.ensure_future(sink.absorb(b"over-the-threshold"))
        try:
            # The create runs on a worker thread. Yield until it has entered,
            # then release the accumulator while it is still parked there.
            await _await_gate(entered, spilling, context="a spill published late")
            # Bounded: a release that started waiting for the in-flight create
            # would deadlock against this gate, so the case must report that
            # rather than hang the suite.
            releasing = asyncio.ensure_future(sink.cleanup())
            done, _ = await asyncio.wait({releasing}, timeout=_GATE_WINDOW_S)
            assert done, (
                "the release must not wait for the in-flight spill create it "
                "cannot complete until this gate is released"
            )
            # ``done`` proves the release finished, not that it succeeded;
            # ``asyncio.wait`` never retrieves a raising task's result.
            await releasing
        finally:
            resume.set()
        await spilling
        return await asyncio.to_thread(lambda: [p.name for p in tmp_path.iterdir()])

    remaining = asyncio.run(run_case())

    assert remaining == [], (
        f"a spill published after release must remove its own file; found {remaining!r}"
    )


def test_a_cancelled_spill_creation_removes_the_file_it_adopted(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create cancelled after adopting must not leave an unowned spill.

    `_create_published_spill` adopts the new file and *then* re-raises the
    cancellation it recorded, so `_spill`'s released check never runs. If the
    abandonment sweep has already released the accumulator, nothing else holds
    this handle: the file would survive the run that the caller's cancellation
    is ending. The cancelled path must close and unlink it itself.
    """
    import cuprum._capture_spill_io as spill_io
    from cuprum._capture_accumulators import build_accumulator
    from cuprum._capture_decode import _DecodeSettings
    from cuprum.capture_policy import FileBackedCapture

    policy = FileBackedCapture(spill_threshold_bytes=4, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    real_create = spill_io._create_spill
    entered = threading.Event()
    resume = threading.Event()

    def gated_create(directory: pathlib.Path | str | None) -> typ.IO[bytes]:
        """Hold the create until the case has cancelled and released."""
        entered.set()
        resume.wait()
        return real_create(directory)

    monkeypatch.setattr(spill_io, "_create_spill", gated_create)

    async def run_case() -> list[str]:
        """Cancel the absorb mid-create, release, then let the create finish."""
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        absorbing = asyncio.ensure_future(sink.absorb(b"over-the-threshold"))
        try:
            await _await_gate(entered, absorbing, context="a cancelled spill create")
            absorbing.cancel()
            releasing = asyncio.ensure_future(sink.cleanup())
            done, _ = await asyncio.wait({releasing}, timeout=_GATE_WINDOW_S)
            assert done, (
                "the release must not wait for the in-flight spill create it "
                "cannot complete until this gate is released"
            )
            # ``done`` proves the release finished, not that it succeeded;
            # ``asyncio.wait`` never retrieves a raising task's result.
            await releasing
        finally:
            resume.set()
        # The cancellation is part of the contract, not incidental: the route
        # must propagate it after cleaning up, not swallow it and return.
        with pytest.raises(asyncio.CancelledError):
            await absorbing
        return await asyncio.to_thread(lambda: [p.name for p in tmp_path.iterdir()])

    remaining = asyncio.run(run_case())

    assert remaining == [], (
        "a spill whose create was cancelled after adopting must remove its "
        f"file; found {remaining!r}"
    )


def test_a_second_cancellation_during_the_release_still_unlinks(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation inside the release close must not skip the unlink.

    `SpillHandle.close` sets its ``closed`` flag before awaiting the file
    close, and the unlink follows that await. A second cancellation landing
    inside the close would skip the unlink for a handle the accumulator has
    already dropped, leaving a closed file nothing names. The release shields
    the close and the unlink as one step, so the cancellation is re-raised
    only after both have finished.
    """
    import threading as _threading

    from cuprum._capture_decode import _DecodeSettings
    from cuprum._capture_file import _FileAccumulator
    from cuprum._capture_spill_io import _publish_spill
    from cuprum.capture_policy import FileBackedCapture

    policy = FileBackedCapture(spill_threshold_bytes=4, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    closing = _threading.Event()
    finish = _threading.Event()

    async def run_case() -> bool:
        """Publish a provisional spill, then cancel the release mid-close."""
        sink = _FileAccumulator(policy=policy, stream="stdout", settings=settings)
        from cuprum._capture_spill_io import _create_spill

        file = await asyncio.to_thread(_create_spill, tmp_path)
        provisional = _publish_spill(file)
        # Reproduce the cancelled-create window: the handle is published, not
        # promoted, and the accumulator is already released.
        sink._provisional = provisional
        sink._handle = provisional
        sink._released = True
        original = file.close

        def parked_close() -> None:
            """Park the file close so a cancellation lands inside it."""
            closing.set()
            finish.wait()
            original()

        monkeypatch.setattr(file, "close", parked_close)
        release = asyncio.ensure_future(sink._release_unadopted_spill())
        try:
            await _await_gate(closing, release, context="a cancelled spill release")
            release.cancel()
        finally:
            finish.set()
        # The release shields close-and-unlink, then re-raises the request it
        # absorbed. Swallowing it here would let the case pass on a release
        # that never propagated the cancellation at all.
        with pytest.raises(asyncio.CancelledError):
            await release
        return not await asyncio.to_thread(lambda: list(tmp_path.iterdir()))

    assert asyncio.run(run_case()), (
        "a cancellation inside the release close must not leave the spill file"
    )
