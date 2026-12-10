"""Prove the supervision path's ownership and cleanup decisions with fakes.

The real-child status and stream contracts live in
`test_ci_environment_lock_supervision_process_contract.py`. This module drives
the suspended start, job attachment, drain, interruption fallback, and resume
failure with a fake process and job on any host.
"""

from __future__ import annotations

import typing as typ

from scripts import environment_lock_supervise as supervise

if typ.TYPE_CHECKING:
    import pytest


class _FailingJob:
    """A job whose termination fails, selecting the tree fallback."""

    def terminate(self) -> bool:
        """Report a failed termination."""
        return False

    def wait_empty(self, _timeout_ms: int = 0) -> bool:
        """Report an empty job."""
        return True

    def close(self) -> None:
        """Release the job uniformly."""


def _attach_failing_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the supervision path a job that cannot terminate its tree."""
    monkeypatch.setattr(
        supervise.WindowsJob,
        "attach",
        lambda _process: _FailingJob(),
    )


class _Completed:
    """A completed process result with a chosen status."""

    def __init__(self, returncode: int) -> None:
        """Store the result status."""
        self.returncode = returncode


class _InterruptedProcess:
    """A child whose first wait is interrupted."""

    pid = 4321

    def __init__(self) -> None:
        """Record that the child has not been terminated yet."""
        self.terminated = False
        self.calls = 0

    def __enter__(self) -> _InterruptedProcess:
        """Return the child as its own context."""
        return self

    def __exit__(self, *_exc: object) -> bool:
        """Leave the exception to the caller."""
        return False

    def wait(self) -> int:
        """Interrupt the first wait, then report termination."""
        self.calls += 1
        if self.calls == 1:
            raise KeyboardInterrupt
        return -15

    def terminate(self) -> None:
        """Record the termination request."""
        self.terminated = True


def test_spawn_and_wait_terminates_the_tree_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An interrupted wait ends the command tree, not only its direct child."""
    calls: list[list[str]] = []
    process = _InterruptedProcess()

    def fake_run(argv: list[str], **_kwargs: object) -> _Completed:
        """Record the tree-termination command instead of running it."""
        calls.append(argv)
        return _Completed(0)

    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    _attach_failing_job(monkeypatch)
    monkeypatch.setattr(supervise.subprocess, "run", fake_run)
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert calls == [["taskkill", "/PID", "4321", "/T", "/F"]], (
        f"the whole tree must be terminated, got: {calls}"
    )
    assert not process.terminated, (
        "the tree kill must replace the direct-child termination"
    )
    assert "did not empty" in capsys.readouterr().err, (
        "the failed job drain must be reported by the caller"
    )


def test_spawn_and_wait_falls_back_without_a_tree_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host without taskkill still terminates the direct child."""
    process = _InterruptedProcess()

    def fake_run(_argv: list[str], **_kwargs: object) -> _Completed:
        """Report that the tree-termination tool is unavailable."""
        message = "taskkill is unavailable"
        raise OSError(message)

    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    _attach_failing_job(monkeypatch)
    monkeypatch.setattr(supervise.subprocess, "run", fake_run)
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert process.terminated, "the direct child must be terminated as a fallback"


def test_spawn_and_wait_reports_an_unconfirmed_tree_kill(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed tree kill is reported rather than treated as completed."""
    process = _InterruptedProcess()

    def fake_run(_argv: list[str], **_kwargs: object) -> _Completed:
        """Report that taskkill could not stop the tree."""
        return _Completed(1)

    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    _attach_failing_job(monkeypatch)
    monkeypatch.setattr(supervise.subprocess, "run", fake_run)
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert process.terminated, "the direct child must still be terminated"
    assert "could not be confirmed stopped" in capsys.readouterr().err, (
        "an unconfirmed tree kill must be reported"
    )


def test_spawn_and_wait_uses_the_job_before_the_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Windows path terminates the job instead of the direct-child fallback."""
    events: list[str] = []
    process = _InterruptedProcess()

    class FakeJob:
        """A job that records termination and release."""

        def terminate(self) -> bool:
            """Record the job termination."""
            events.append("terminate")
            return True

        def close(self) -> None:
            """Record the job release."""
            events.append("close")

    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    monkeypatch.setattr(
        supervise.WindowsJob,
        "attach",
        lambda _process: FakeJob(),
    )
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    monkeypatch.setattr(
        supervise,
        "_terminate_tree",
        lambda _process: events.append("fallback"),
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 130, (
        "an interrupted wait must report status 130"
    )
    assert events == ["terminate", "close"], (
        f"the job, not the fallback, must clean up: {events}"
    )


class _NormalProcess:
    """A child that exits normally with a chosen status."""

    pid = 4321

    def __init__(self, status: int) -> None:
        """Store the status the child reports."""
        self.status = status
        self.terminated = False

    def __enter__(self) -> _NormalProcess:
        """Return the child as its own context."""
        return self

    def __exit__(self, *_exc: object) -> bool:
        """Leave the exception to the caller."""
        return False

    def wait(self) -> int:
        """Report the child's status, or the termination signal once ended."""
        if self.terminated:
            return -15
        return self.status

    def terminate(self) -> None:
        """Record a termination request."""
        self.terminated = True


class _RecordingJob:
    """A job that records its normal-exit drain outcome."""

    def __init__(self, drained: bool, *, terminated: bool = True) -> None:
        """Store the drain and termination results the job reports."""
        self.drained = drained
        self.terminated = terminated
        self.calls: list[str] = []

    def terminate(self) -> bool:
        """Record a termination attempt and report its outcome."""
        self.calls.append("terminate")
        return self.terminated

    def wait_empty(self, _timeout_ms: int = 0) -> bool:
        """Record the normal-exit drain."""
        self.calls.append("drain")
        return self.drained

    def active_process_ids(self) -> list[int]:
        """Report the lingering member the drain left behind."""
        return [4321]

    def close(self) -> None:
        """Record the job release."""
        self.calls.append("close")


def test_spawn_and_wait_reports_an_unresumable_child(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A child that cannot be resumed fails visibly instead of running late."""
    process = _NormalProcess(0)
    job = _RecordingJob(drained=True)
    monkeypatch.setattr(supervise, "resume_process", lambda _pid: False)
    monkeypatch.setattr(supervise.WindowsJob, "attach", lambda _process: job)
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 1, (
        "an unresumable child must not look successful"
    )
    assert job.calls == ["terminate", "close"], (
        f"the suspended child must be terminated and released: {job.calls}"
    )
    assert "could not be resumed" in capsys.readouterr().err, (
        "the resume failure must be reported"
    )


def test_spawn_and_wait_fails_without_a_job(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Windows child that cannot join a job must not run unsupervised."""
    process = _NormalProcess(0)
    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    monkeypatch.setattr(supervise.WindowsJob, "attach", lambda _process: None)
    monkeypatch.setattr(
        supervise.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("no taskkill")),
    )
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 1, (
        "an unsupervised child must not look successful"
    )
    assert process.terminated, "the suspended child must be terminated"
    assert "could not own the suspended child" in capsys.readouterr().err, (
        "the missing job must be reported"
    )


def test_spawn_and_wait_reports_an_unconfirmed_termination(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A drain and termination failure must fail rather than release silently."""
    process = _NormalProcess(0)
    job = _RecordingJob(drained=False, terminated=False)
    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    monkeypatch.setattr(supervise.WindowsJob, "attach", lambda _process: job)
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 1, (
        "an unconfirmed termination must fail the run"
    )
    assert job.calls == ["drain", "terminate", "close"], (
        f"the job must be released only after the failed termination: {job.calls}"
    )
    assert "could not be confirmed" in capsys.readouterr().err, (
        "the unconfirmed termination must be reported"
    )


def test_spawn_and_wait_fails_when_a_lingering_job_is_terminated(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Forced cleanup fails the run because required work may have been cut."""
    process = _NormalProcess(5)
    job = _RecordingJob(drained=False)
    monkeypatch.setattr(supervise, "resume_process", lambda _pid: True)
    monkeypatch.setattr(supervise.WindowsJob, "attach", lambda _process: job)
    monkeypatch.setattr(
        supervise.subprocess,
        "Popen",
        lambda *_args, **_kwargs: process,
    )
    assert supervise.spawn_and_wait(["fake"], {}) == 1, (
        "a terminated lingering tree must not look successful"
    )
    assert job.calls == ["drain", "terminate", "close"], (
        f"a normal exit must drain and terminate before release: {job.calls}"
    )
    err = capsys.readouterr().err
    assert "pids: [4321]" in err, "the terminated member ids must be reported"
    assert "they were terminated" in err, (
        "the terminated lingering processes must be reported"
    )
