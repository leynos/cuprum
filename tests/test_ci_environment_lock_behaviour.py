"""Prove the worktree environment guard serializes real processes.

The contract is about lock lifetime, so every concurrency test uses a FIFO or
pipe handshake. A holder announces that it has acquired, a contender proves it
reached the wait, and the consumer marker is asserted absent until the holder is
released. Deadlines only turn a hang into a named failure; no test passes
because a sleep happened to be long enough.
"""

from __future__ import annotations

import os
import pathlib as pth
import re
import shlex
import signal
import sys

import pytest

from scripts import environment_lock as guard
from tests.helpers.environment_lock_support import (
    FakeUv,
    Fifo,
    GuardOptions,
    base_environment,
    make_guard_worktree,
    owned_process,
    read_until,
    run_guard,
    spawn_guard,
    wait_process,
)

posix_only = pytest.mark.skipif(
    os.name == "nt",
    reason="the process-lifetime fixture uses POSIX FIFOs and process groups",
)


@posix_only
def test_a_contender_waits_and_does_not_start_its_consumer(
    tmp_path: pth.Path,
) -> None:
    """A second gate reaches acquisition but its command waits for release."""
    root = make_guard_worktree(tmp_path)
    marker = tmp_path / "contender-ran"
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
                    f"printf ready > {shlex.quote(str(event.path))}; "
                    f"read held < {shlex.quote(str(release.path))}"
                ),
            ],
            options=GuardOptions(start_new_session=True),
        )
        with owned_process(holder, kill_group=True):
            event.read_until("ready")

            busy = run_guard(root, ["true"], options=GuardOptions(nonblocking=True))
            assert busy.returncode == guard.LOCK_TIMEOUT_EXIT, (
                f"a held lock must refuse a non-blocking contender: {busy.stderr}"
            )
            assert "held by pid" in busy.stderr, (
                f"the refusal must name the holder: {busy.stderr}"
            )

            contender = spawn_guard(
                root,
                ["sh", "-c", f"printf ran > {shlex.quote(str(marker))}"],
                options=GuardOptions(timeout=20, start_new_session=True),
            )
            with owned_process(contender, kill_group=True):
                assert contender.stderr is not None, (
                    "the contender must expose its contention diagnostic"
                )
                read_until(contender.stderr.fileno(), "waiting up to")
                assert not marker.exists(), (
                    "the contender's command must not run while the holder is active"
                )

                release.write("x")
                status, _out, _err = wait_process(holder, kill_group=True)
                assert status == 0, "the holder must complete normally"

                status, _out, err = wait_process(contender, kill_group=True)
                assert status == 0, f"the contender must complete after release: {err}"
            assert marker.exists(), "the contender's command must run after release"


@posix_only
def test_an_exhausted_wait_reports_bound_elapsed_and_holder(
    tmp_path: pth.Path,
) -> None:
    """A timed-out contender names the bound, elapsed wait, and holder."""
    root = make_guard_worktree(tmp_path)
    with (
        Fifo(tmp_path / "timeout-event.fifo") as event,
        Fifo(tmp_path / "timeout-release.fifo") as release,
    ):
        holder = spawn_guard(
            root,
            [
                "sh",
                "-c",
                (
                    f"printf ready > {shlex.quote(str(event.path))}; "
                    f"read held < {shlex.quote(str(release.path))}"
                ),
            ],
            options=GuardOptions(start_new_session=True),
        )
        with owned_process(holder, kill_group=True):
            event.read_until("ready")
            expired = run_guard(root, ["true"], options=GuardOptions(timeout=0.2))
            assert expired.returncode == guard.LOCK_TIMEOUT_EXIT, (
                f"an exhausted bound must exit 75: {expired.stderr}"
            )
            assert re.fullmatch(
                r"\[cuprum env-lock\] waiting up to 0\.2s for "
                r".*cuprum-environment\.lock; held by pid \d+ \(.*\); "
                r"another gate owns this worktree's project environment\n"
                r"\[cuprum env-lock\] gave up after \d+\.\d+s \(bound 0\.2s\) "
                r"waiting for .*cuprum-environment\.lock; held by pid \d+ "
                r"\(.*\); the guarded command did not start\n",
                expired.stderr,
            ), f"the timeout diagnostic is unexpected: {expired.stderr}"
            release.write("x")
            status, _out, err = wait_process(holder, kill_group=True)
            assert status == 0, f"the holder must complete normally: {err}"


def test_a_grouped_command_still_rejects_a_foreign_environment(
    tmp_path: pth.Path,
) -> None:
    """A shell script that runs uv must not escape the environment checks."""
    root = make_guard_worktree(tmp_path)
    environment = base_environment()
    environment["UV_PROJECT_ENVIRONMENT"] = str(tmp_path / "foreign-venv")
    refused = run_guard(
        root,
        ["sh", "-c", "true"],
        options=GuardOptions(env=environment, grouped=True),
    )
    assert refused.returncode == guard.CONFIGURATION_EXIT, (
        f"a grouped command must not bypass the redirection policy: {refused.stderr}"
    )
    allowed = run_guard(
        root,
        ["sh", "-c", "true"],
        options=GuardOptions(grouped=True),
    )
    assert allowed.returncode == 0, (
        f"the grouped command must run with the worktree environment: {allowed.stderr}"
    )


@posix_only
def test_a_child_can_outlive_the_foreground_holder(tmp_path: pth.Path) -> None:
    """The lock lives until the last environment-using child closes it."""
    root = make_guard_worktree(tmp_path)
    with (
        Fifo(tmp_path / "event.fifo") as event,
        Fifo(tmp_path / "release.fifo") as release,
    ):
        inner = f"read held < {shlex.quote(str(release.path))}"
        holder_command = (
            f"sh -c {shlex.quote(inner)} >/dev/null 2>&1 & "
            f"printf ready > {shlex.quote(str(event.path))}; exit 0"
        )
        holder = spawn_guard(
            root,
            ["sh", "-c", holder_command],
            options=GuardOptions(start_new_session=True),
        )
        with owned_process(holder, kill_group=True):
            event.read_until("ready")
            status, _out, _err = wait_process(holder, kill_group=True)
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
    root = make_guard_worktree(tmp_path)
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
def test_an_adopting_child_keeps_the_parent_reentrant(tmp_path: pth.Path) -> None:
    """A descriptor-closing sibling re-enters after another child adopts."""
    root = make_guard_worktree(tmp_path)
    guard_path = pth.Path(__file__).resolve().parents[1] / "scripts"
    guard_path /= "environment_lock.py"
    script = (
        "import os, subprocess, sys\n"
        "marker = os.environ['CUPRUM_ENVIRONMENT_LOCK_HELD']\n"
        "fd = int(marker.rsplit(':', 2)[2])\n"
        f"base = [sys.executable, {str(guard_path)!r}, '--worktree', {str(root)!r},\n"
        "        '--timeout', '5', '--', sys.executable, '-c', 'pass']\n"
        "adopting = subprocess.run(base, pass_fds=(fd,))\n"
        "closing = subprocess.run(base)\n"
        "raise SystemExit(adopting.returncode or closing.returncode)\n"
    )
    completed = run_guard(
        root,
        [sys.executable, "-c", script],
        options=GuardOptions(timeout=20),
    )
    assert completed.returncode == 0, (
        "an adopting child must not lock the parent's other guards out: "
        f"{completed.stderr}"
    )


@posix_only
def test_independent_worktrees_do_not_block_each_other(
    tmp_path: pth.Path,
) -> None:
    """Two worktrees hold their own locks and both holders start."""
    first = make_guard_worktree(tmp_path / "first")
    second = make_guard_worktree(tmp_path / "second")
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
                    f"printf ready > {shlex.quote(str(first_event.path))}; "
                    f"read held < {shlex.quote(str(first_release.path))}"
                ),
            ],
            options=GuardOptions(start_new_session=True),
        )
        with owned_process(holder_one, kill_group=True):
            holder_two = spawn_guard(
                second,
                [
                    "sh",
                    "-c",
                    (
                        f"printf ready > {shlex.quote(str(second_event.path))}; "
                        f"read held < {shlex.quote(str(second_release.path))}"
                    ),
                ],
                options=GuardOptions(start_new_session=True),
            )
            with owned_process(holder_two, kill_group=True):
                first_event.read_until("ready")
                second_event.read_until("ready")
                first_release.write("x")
                second_release.write("x")
                assert wait_process(holder_one, kill_group=True)[0] == 0, (
                    "the first worktree must finish"
                )
                assert wait_process(holder_two, kill_group=True)[0] == 0, (
                    "the second worktree must finish"
                )


@posix_only
def test_exit_status_and_streams_reach_the_caller(tmp_path: pth.Path) -> None:
    """A guarded failure is the command's own status and output."""
    root = make_guard_worktree(tmp_path)
    completed = run_guard(
        root,
        ["sh", "-c", "printf out; printf err >&2; exit 7"],
    )
    assert completed.returncode == 7, "the guarded status must propagate"
    assert completed.stdout == "out", "standard output must propagate"
    assert completed.stderr == "err", "standard error must propagate"


@posix_only
def test_a_guarded_command_dies_of_sigpipe_by_default(tmp_path: pth.Path) -> None:
    """A real command gets the default action, not Python's ignored signal."""
    root = make_guard_worktree(tmp_path)
    completed = run_guard(root, ["sh", "-c", "kill -PIPE $$; printf survived"])
    assert completed.returncode == -signal.SIGPIPE, (
        f"SIGPIPE must end the command: {completed.returncode} {completed.stdout}"
    )


@posix_only
def test_a_failed_launch_is_not_killed_by_a_closed_pipe(tmp_path: pth.Path) -> None:
    """The launcher outlives its own report when nobody reads it."""
    root = make_guard_worktree(tmp_path)
    missing = str(tmp_path / "missing")
    reported = run_guard(root, [missing])
    assert reported.returncode == 127, f"wrong status: {reported.stderr}"
    assert "could not start" in reported.stderr, reported.stderr

    launcher = spawn_guard(root, [missing])
    with owned_process(launcher, kill_group=False):
        assert launcher.stderr is not None, "the launcher must have a stderr pipe"
        launcher.stderr.close()
        status = launcher.wait(timeout=60)
    assert status != -signal.SIGPIPE, "the unread report must not kill the launcher"


@posix_only
def test_foreign_project_environment_is_refused_before_execution(
    tmp_path: pth.Path,
) -> None:
    """The launcher refuses a redirected environment with its own status."""
    root = make_guard_worktree(tmp_path)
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
