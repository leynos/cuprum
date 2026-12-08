"""Prove the launcher's policy and wait algorithm without real contention.

The process-level contract in `test_ci_environment_lock_behaviour.py` covers
lock lifetime. This module covers the decisions made before acquisition: the
canonical worktree and lock path, every supported uv redirection, the working
directory, the ``uv venv`` positional path, timeout validation, and the
retry algorithm with injected clocks.
"""

from __future__ import annotations

import dataclasses as dc
import os
import pathlib as pth
import signal

import pytest

from scripts import environment_lock as guard
from scripts import environment_lock_backend as backend
from tests.helpers.environment_lock_fixture import make_guard_worktree
from tests.helpers.environment_lock_support import GuardOptions, run_guard


@dc.dataclass(slots=True)
class _WaitState:
    """Clock, attempts, and reports for one injected acquisition."""

    now: float = 0.0
    tries: int = 0
    reports: list[tuple[pth.Path, float]] = dc.field(default_factory=list)


def test_canonical_worktree_requires_a_project(tmp_path: pth.Path) -> None:
    """A directory without pyproject.toml is refused before any command runs."""
    with pytest.raises(guard.ConfigurationError, match=r"pyproject"):
        guard.canonical_worktree(tmp_path)


def test_lock_path_defaults_under_the_ignored_cache(tmp_path: pth.Path) -> None:
    """The default lock is the clean-safe ignored path, not .venv."""
    root = make_guard_worktree(tmp_path)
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
    root = make_guard_worktree(tmp_path)
    resolved = {
        key: str(tmp_path / value) if value == "elsewhere" else value
        for key, value in environment.items()
    }
    command = ["uv", *arguments]
    with pytest.raises(guard.ConfigurationError):
        guard.require_shared_environment(command, resolved, root, cwd=root)


def test_a_foreign_active_environment_is_rejected(tmp_path: pth.Path) -> None:
    """--active with another VIRTUAL_ENV would bypass the locked environment."""
    root = make_guard_worktree(tmp_path)
    environment = {"VIRTUAL_ENV": str(tmp_path / "other-venv")}
    with pytest.raises(guard.ConfigurationError, match=r"VIRTUAL_ENV"):
        guard.require_shared_environment(
            ["uv", "--active", "run"],
            environment,
            root,
            cwd=root,
        )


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
    root = make_guard_worktree(tmp_path)
    resolved = {
        key: value.format(root=root) if isinstance(value, str) else value
        for key, value in environment.items()
    }
    guard.require_shared_environment(
        ["uv", "--active", "run", "pytest"],
        resolved,
        root,
        cwd=root,
    )


def test_a_foreign_working_directory_is_rejected(tmp_path: pth.Path) -> None:
    """A guarded uv command must use the worktree's working directory."""
    root = make_guard_worktree(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(guard.ConfigurationError, match=r"current working directory"):
        guard.require_shared_environment(
            ["uv", "run", "pytest"],
            {},
            root,
            cwd=other,
        )
    guard.require_shared_environment(["uv", "run", "pytest"], {}, root, cwd=root)


@pytest.mark.parametrize(
    ("arguments", "allowed"),
    [
        (("--clear", "{root}/.venv"), True),
        (("--clear",), True),
        (("--python", "3.13", "--clear", "{root}/.venv"), True),
        (("--quiet", "--clear", "{root}/.venv"), True),
        (("--clear", "--", "{root}/.venv"), True),
        (("--clear", "{other}/.venv"), False),
        (("--python", "3.13", "--clear", "{other}/.venv"), False),
        (("--quiet", "--clear", "{other}/.venv"), False),
        (("--clear", "--", "{other}/.venv"), False),
    ],
)
def test_venv_positional_path_must_be_the_protected_environment(
    tmp_path: pth.Path,
    arguments: tuple[str, ...],
    allowed: bool,
) -> None:
    """``uv venv <path> --clear`` must not clear another worktree's environment."""
    root = make_guard_worktree(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    command = [
        "uv",
        "venv",
        *(argument.format(root=root, other=other) for argument in arguments),
    ]
    if allowed:
        guard.require_shared_environment(command, {}, root, cwd=root)
        return
    with pytest.raises(guard.ConfigurationError, match=r"uv venv path"):
        guard.require_shared_environment(command, {}, root, cwd=root)


def test_a_dash_prefixed_venv_operand_after_the_separator_is_rejected(
    tmp_path: pth.Path,
) -> None:
    """A path after ``--`` is an operand even when it starts with a dash."""
    root = make_guard_worktree(tmp_path)
    command = ["uv", "venv", "--clear", "--", "-/../../other/.venv"]
    with pytest.raises(guard.ConfigurationError, match=r"uv venv path"):
        guard.require_shared_environment(command, {}, root, cwd=root)


def test_a_cache_dir_value_does_not_hide_the_venv_subcommand(
    tmp_path: pth.Path,
) -> None:
    """The subcommand position, not a value that spells ``venv``, is read."""
    root = make_guard_worktree(tmp_path)
    command = ["uv", "--cache-dir", "venv", "venv", str(root / ".venv")]
    guard.require_shared_environment(command, {}, root, cwd=root)
    command[4] = str(tmp_path / "other" / ".venv")
    with pytest.raises(guard.ConfigurationError, match=r"uv venv path"):
        guard.require_shared_environment(command, {}, root, cwd=root)


def test_a_global_option_value_does_not_hide_the_venv_subcommand(
    tmp_path: pth.Path,
) -> None:
    """A value-taking global option must not be read as the subcommand."""
    root = make_guard_worktree(tmp_path)
    other = tmp_path / "other" / ".venv"
    command = [
        "uv",
        "--python-preference",
        "only-system",
        "venv",
        "--clear",
        str(other),
    ]
    with pytest.raises(guard.ConfigurationError, match=r"uv venv path"):
        guard.require_shared_environment(command, {}, root, cwd=root)


def test_a_child_directory_option_is_accepted_after_the_separator(
    tmp_path: pth.Path,
) -> None:
    """A child's own option is outside uv's parse once ``--`` separates it."""
    root = make_guard_worktree(tmp_path)
    command = ["uv", "run", "--", "python", "--directory", str(tmp_path / "work")]
    guard.require_shared_environment(command, {}, root, cwd=root)


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -1.0])
def test_non_finite_timeouts_are_rejected(value: float) -> None:
    """A non-finite or negative bound would wait forever or mean nothing."""
    with pytest.raises(ValueError, match=r"finite"):
        guard.acquire_lock(-1, lock_path=pth.Path("lock"), timeout=value)


def test_the_cli_rejects_a_non_finite_timeout(tmp_path: pth.Path) -> None:
    """The launcher reports a bad bound as a configuration refusal."""
    root = make_guard_worktree(tmp_path)
    completed = run_guard(
        root,
        ["true"],
        options=GuardOptions(timeout=float("nan")),
    )
    assert completed.returncode == guard.CONFIGURATION_EXIT, (
        f"a non-finite timeout must be refused: {completed.stderr}"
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


def test_restore_signal_dispositions_resets_sigpipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python's ignored SIGPIPE must not leak into the guarded command."""
    if os.name != "posix":
        pytest.skip("SIGPIPE is a POSIX signal")

    calls: list[tuple[int, object]] = []
    monkeypatch.setattr(
        guard.signal,
        "signal",
        lambda signum, handler: calls.append((signum, handler)),
    )
    guard._restore_signal_dispositions()
    assert calls == [(signal.SIGPIPE, signal.SIG_DFL)], (
        f"the guard must restore SIGPIPE, got: {calls}"
    )


def test_the_lock_file_records_the_holder(tmp_path: pth.Path) -> None:
    """The lock file names the holder for contention diagnostics."""
    root = make_guard_worktree(tmp_path)
    lock = guard.lock_path_for(root, None)
    fd = backend.open_lock_file(lock)
    try:
        backend.write_holder(fd, ["uv", "run", "pytest"])
        assert backend.holder_description(lock) == (
            f"held by pid {os.getpid()} (uv)"
        ), "the holder record must carry the pid and program name only"
    finally:
        os.close(fd)


def test_a_missing_holder_record_is_explicitly_absent(tmp_path: pth.Path) -> None:
    """A lock without a holder record reports ``None``, not a fake holder."""
    assert backend.holder_description(tmp_path / "missing.lock") is None, (
        "a missing lock file must not be reported as a holder"
    )
    assert backend.holder_pid(tmp_path / "missing.lock") is None, (
        "a missing lock file must not report a holder pid"
    )


def test_an_unreadable_holder_record_is_explicitly_absent(tmp_path: pth.Path) -> None:
    """A read failure is reported as absence, not disguised as a holder."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("occupied", encoding="utf-8")
    unreadable = blocker / "environment.lock"
    assert backend.holder_description(unreadable) is None, (
        "an unreadable lock path must not be reported as a holder"
    )
    assert backend.holder_pid(unreadable) is None, (
        "an unreadable lock path must not report a holder pid"
    )


def test_a_marker_from_an_exited_owner_does_not_reenter(tmp_path: pth.Path) -> None:
    """A descendant that outlived its owner must acquire the lock again."""
    root = make_guard_worktree(tmp_path)
    request = guard.LockRequest(
        worktree=root, lock_path=guard.lock_path_for(root, None)
    )
    fd = backend.open_lock_file(request.lock_path)
    identity = os.path.normcase(str(request.lock_path))
    live = {guard.MARKER_ENV: f"{identity}:{os.getpid()}"}
    try:
        backend.write_holder(fd, ["uv"])
        backend.acquire_lock(fd, lock_path=request.lock_path, timeout=0)
        stale = {guard.MARKER_ENV: f"{identity}:{os.getpid() + 1}"}
        assert guard._marker_matches(live, request), (
            "the live holder's marker must remain reentrant"
        )
        assert not guard._marker_matches(stale, request), (
            "a marker naming another holder must not re-enter"
        )
        assert not guard._marker_matches({guard.MARKER_ENV: identity}, request), (
            "a marker without a holder pid must not re-enter"
        )
    finally:
        os.close(fd)
    assert not guard._marker_matches(live, request), (
        "a marker from an owner that no longer holds the lock must not re-enter"
    )


def test_acquire_lock_rechecks_the_deadline_after_sleeping() -> None:
    """A sleep that overshoots the bound must not start the command."""
    state = _WaitState()

    def try_lock(_fd: int) -> bool:
        """Fail the first attempt, then report a free lock."""
        state.tries += 1
        return state.tries > 1

    def sleep(_seconds: float) -> None:
        """Overshoot the bound, as a descheduled process can."""
        state.now += 10.0

    hooks = guard.WaitHooks(
        try_lock=try_lock,
        clock=lambda: state.now,
        sleep=sleep,
        report=lambda _path, _timeout: None,
    )
    with pytest.raises(guard.LockTimeoutError):
        guard.acquire_lock(-1, lock_path=pth.Path("lock"), timeout=1.0, hooks=hooks)
    assert state.tries == 1, (
        f"a lock freed after the deadline must not be taken: {state}"
    )
