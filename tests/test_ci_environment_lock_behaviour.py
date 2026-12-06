"""Prove the worktree environment guard serializes real processes.

The contract is about lock lifetime, so every concurrency test uses a FIFO or
pipe handshake. A holder announces that it has acquired, a contender proves it
reached the wait, and the consumer marker is asserted absent until the holder is
released. Deadlines only turn a hang into a named failure; no test passes
because a sleep happened to be long enough.
"""

from __future__ import annotations

import dataclasses as dc
import os
import pathlib as pth
import sys

import pytest

from scripts import environment_lock as guard
from scripts import environment_lock_backend as guard_backend
from tests.helpers.environment_lock_support import (
    FakeUv,
    Fifo,
    GuardOptions,
    base_environment,
    read_until,
    run_guard,
    spawn_guard,
    wait_process,
)

posix_only = pytest.mark.skipif(
    os.name == "nt",
    reason="the process-lifetime fixture uses POSIX FIFOs and process groups",
)


@dc.dataclass(slots=True)
class _WaitState:
    """Clock, attempts, and reports for one injected acquisition."""

    now: float = 0.0
    tries: int = 0
    reports: list[tuple[pth.Path, float]] = dc.field(default_factory=list)


def _worktree(tmp_path: pth.Path) -> pth.Path:
    """Create a minimal worktree the launcher accepts."""
    root = tmp_path / "worktree"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


def test_canonical_worktree_requires_a_project(tmp_path: pth.Path) -> None:
    """A tmp_path without pyproject.toml is refused before any command runs."""
    with pytest.raises(guard.ConfigurationError, match=r"pyproject"):
        guard.canonical_worktree(tmp_path)


def test_lock_path_defaults_under_the_ignored_cache(tmp_path: pth.Path) -> None:
    """The default lock is the clean-safe ignored path, not .venv."""
    root = _worktree(tmp_path)
    lock = guard.lock_path_for(root, None)
    assert lock == (root / ".cache" / "cuprum-environment.lock").resolve(), (
        f"the lock must live under .cache; got {lock}"
    )


@pytest.mark.parametrize(
    ("environment", "arguments"),
    [
        ({"UV_PROJECT_ENVIRONMENT": "elsewhere"}, ()),
        ({"UV_PROJECT": "elsewhere"}, ()),
        ({"UV_WORKING_DIR": "elsewhere"}, ()),
        ({}, ("--project", "elsewhere")),
        ({}, ("--directory", "elsewhere")),
        ({}, ("--project=elsewhere",)),
        ({}, ("--directory=elsewhere",)),
    ],
)
def test_foreign_environment_redirection_is_rejected(
    tmp_path: pth.Path,
    environment: dict[str, str],
    arguments: tuple[str, ...],
) -> None:
    """Every uv redirection outside the worktree fails before acquisition."""
    root = _worktree(tmp_path)
    resolved = {
        key: str(tmp_path / value) if value == "elsewhere" else value
        for key, value in environment.items()
    }
    command = ["uv", *arguments]
    with pytest.raises(guard.ConfigurationError):
        guard.require_shared_environment(command, resolved, root)


def test_a_foreign_active_environment_is_rejected(tmp_path: pth.Path) -> None:
    """--active with another VIRTUAL_ENV would bypass the locked environment."""
    root = _worktree(tmp_path)
    environment = {"VIRTUAL_ENV": str(tmp_path / "other-venv")}
    with pytest.raises(guard.ConfigurationError, match=r"VIRTUAL_ENV"):
        guard.require_shared_environment(["uv", "--active", "run"], environment, root)


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {"UV_PYTHON": "3.13"},
        {"UV_PROJECT_ENVIRONMENT": "{root}/.venv"},
        {"VIRTUAL_ENV": "{root}/.venv"},
    ],
)
def test_supported_environment_controls_are_accepted(
    tmp_path: pth.Path,
    environment: dict[str, str],
) -> None:
    """Interpreter selection and the protected environment stay supported."""
    root = _worktree(tmp_path)
    resolved = {
        key: value.format(root=root) if isinstance(value, str) else value
        for key, value in environment.items()
    }
    guard.require_shared_environment(
        ["uv", "--active", "run", "pytest"], resolved, root
    )


def test_try_lock_windows_uses_non_blocking_locking() -> None:
    """The Windows attempt translates a held byte-range lock into a refusal."""
    calls: list[tuple[int, int, int]] = []

    class FakeMsvcrt:
        """A stand-in for msvcrt exposing the two names the guard uses."""

        LK_NBLCK = 7

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Record the attempt and report success."""
            calls.append((fd, mode, count))

    assert guard_backend._try_lock_windows(3, module=FakeMsvcrt), (
        "a successful byte-range lock must report acquisition"
    )
    assert calls == [(3, 7, 1)], f"the attempt used unexpected arguments: {calls}"

    class HeldMsvcrt(FakeMsvcrt):
        """A stand-in whose lock attempt reports contention."""

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            """Raise the error Windows uses for a held lock."""
            raise OSError("locked")

    assert not guard_backend._try_lock_windows(3, module=HeldMsvcrt), (
        "a held byte-range lock must report contention"
    )


def test_acquire_lock_reports_once_then_succeeds() -> None:
    """The wait algorithm reports contention once and retries until acquired."""
    state = _WaitState()

    def try_lock(_fd: int) -> bool:
        """Fail twice, then succeed."""
        state.tries += 1
        return state.tries >= 3

    def sleep(seconds: float) -> None:
        """Advance the injected clock rather than sleeping."""
        state.now += seconds

    hooks = guard.WaitHooks(
        try_lock=try_lock,
        clock=lambda: state.now,
        sleep=sleep,
        report=lambda path, timeout: state.reports.append((path, timeout)),
    )
    guard.acquire_lock(-1, lock_path=pth.Path("lock"), timeout=5.0, hooks=hooks)
    assert state.tries == 3, f"the guard must retry until acquired: {state}"
    assert len(state.reports) == 1, f"contention must be reported once: {state}"


def test_acquire_lock_fails_before_the_command_can_start() -> None:
    """An exhausted bound raises rather than permitting an unguarded command."""
    state = _WaitState()

    def sleep(seconds: float) -> None:
        """Advance the injected clock."""
        state.now += seconds

    hooks = guard.WaitHooks(
        try_lock=lambda _fd: False,
        clock=lambda: state.now,
        sleep=sleep,
        report=lambda _path, _timeout: None,
    )
    with pytest.raises(guard.LockTimeoutError):
        guard.acquire_lock(-1, lock_path=pth.Path("lock"), timeout=0.2, hooks=hooks)


@posix_only
def test_a_contender_waits_and_does_not_start_its_consumer(
    tmp_path: pth.Path,
) -> None:
    """A second gate reaches acquisition but its command waits for release."""
    root = _worktree(tmp_path)
    marker = tmp_path / "contender-ran"
    with (
        Fifo(tmp_path / "event.fifo") as event,
        Fifo(tmp_path / "release.fifo") as release,
    ):
        holder = spawn_guard(
            root,
            ["sh", "-c", f"printf ready > {event.path}; read held < {release.path}"],
        )
        event.read_until("ready")

        busy = run_guard(root, ["true"], options=GuardOptions(nonblocking=True))
        assert busy.returncode == guard.LOCK_TIMEOUT_EXIT, (
            f"a held lock must refuse a non-blocking contender: {busy.stderr}"
        )

        contender = spawn_guard(
            root,
            ["sh", "-c", f"printf ran > {marker}"],
            options=GuardOptions(timeout=20),
        )
        assert contender.stderr is not None, (
            "the contender must expose its contention diagnostic"
        )
        read_until(contender.stderr.fileno(), "waiting up to")
        assert not marker.exists(), (
            "the contender's command must not run while the holder is active"
        )

        release.write("x")
        status, _out, _err = wait_process(holder)
        assert status == 0, "the holder must complete normally"

    status, _out, err = wait_process(contender)
    assert status == 0, f"the contender must complete after release: {err}"
    assert marker.exists(), "the contender's command must run after release"


@posix_only
def test_a_child_can_outlive_the_foreground_holder(tmp_path: pth.Path) -> None:
    """The lock lives until the last environment-using child closes it."""
    root = _worktree(tmp_path)
    with (
        Fifo(tmp_path / "event.fifo") as event,
        Fifo(tmp_path / "release.fifo") as release,
    ):
        holder = spawn_guard(
            root,
            [
                "sh",
                "-c",
                (
                    f"sh -c 'read held < {release.path}' >/dev/null 2>&1 & "
                    f"printf ready > {event.path}; exit 0"
                ),
            ],
        )
        event.read_until("ready")
        status, _out, _err = wait_process(holder)
        assert status == 0, "the foreground holder must exit normally"

        busy = run_guard(root, ["true"], options=GuardOptions(nonblocking=True))
        assert busy.returncode == guard.LOCK_TIMEOUT_EXIT, (
            "the background child must keep the lock held"
        )

        release.write("x")
        completed = run_guard(root, ["true"], options=GuardOptions(timeout=10))
        assert completed.returncode == 0, (
            f"the next gate must acquire once the child exits: {completed.stderr}"
        )


@posix_only
def test_nested_guard_in_the_same_process_tree_is_reentrant(
    tmp_path: pth.Path,
) -> None:
    """A descendant targeting the same lock runs without deadlocking."""
    root = _worktree(tmp_path)
    guard_path = pth.Path(__file__).resolve().parents[1] / "scripts"
    guard_path /= "environment_lock.py"
    script = (
        "import subprocess, sys\n"
        "result = subprocess.run([\n"
        f"    sys.executable, {str(guard_path)!r},\n"
        f"    '--worktree', {str(root)!r}, '--timeout', '1', '--',\n"
        "    sys.executable, '-c', 'pass',\n"
        "])\n"
        "raise SystemExit(result.returncode)\n"
    )
    completed = run_guard(
        root,
        [sys.executable, "-c", script],
        options=GuardOptions(timeout=20),
    )
    assert completed.returncode == 0, (
        "the nested guard must inherit the outer lock rather than wait: "
        f"{completed.stderr}"
    )


@posix_only
def test_independent_worktrees_do_not_block_each_other(
    tmp_path: pth.Path,
) -> None:
    """Two worktrees hold their own locks and both holders start."""
    first = _worktree(tmp_path / "first")
    second = _worktree(tmp_path / "second")
    with (
        Fifo(tmp_path / "first-event.fifo") as first_event,
        Fifo(tmp_path / "first-release.fifo") as first_release,
        Fifo(tmp_path / "second-event.fifo") as second_event,
        Fifo(tmp_path / "second-release.fifo") as second_release,
    ):
        holder_one = spawn_guard(
            first,
            [
                "sh",
                "-c",
                (
                    f"printf ready > {first_event.path}; "
                    f"read held < {first_release.path}"
                ),
            ],
        )
        holder_two = spawn_guard(
            second,
            [
                "sh",
                "-c",
                (
                    f"printf ready > {second_event.path}; "
                    f"read held < {second_release.path}"
                ),
            ],
        )
        first_event.read_until("ready")
        second_event.read_until("ready")
        first_release.write("x")
        second_release.write("x")
        assert wait_process(holder_one)[0] == 0, "the first worktree must finish"
        assert wait_process(holder_two)[0] == 0, "the second worktree must finish"


@posix_only
def test_exit_status_and_streams_reach_the_caller(tmp_path: pth.Path) -> None:
    """A guarded failure is the command's own status and output."""
    root = _worktree(tmp_path)
    completed = run_guard(
        root,
        ["sh", "-c", "printf out; printf err >&2; exit 7"],
    )
    assert completed.returncode == 7, "the guarded status must propagate"
    assert completed.stdout == "out", "standard output must propagate"
    assert completed.stderr == "err", "standard error must propagate"


@posix_only
def test_foreign_project_environment_is_refused_before_execution(
    tmp_path: pth.Path,
) -> None:
    """The launcher refuses a redirected environment with its own status."""
    root = _worktree(tmp_path)
    fake = FakeUv.create(tmp_path)
    environment = base_environment(
        extra={"UV_PROJECT_ENVIRONMENT": str(tmp_path / "other")}
    )
    completed = run_guard(
        root,
        [str(fake.executable), "--version"],
        options=GuardOptions(env=environment),
    )
    assert completed.returncode == guard.CONFIGURATION_EXIT, (
        f"a foreign environment must be refused: {completed.stderr}"
    )
    assert "UV_PROJECT_ENVIRONMENT" in completed.stderr, (
        "the diagnostic must name the rejected variable"
    )
