"""Prove direct Make invocations acquire the worktree environment lock.

A disposable worktree contains the real Makefile and guard plus a fake ``uv``
that blocks after announcing its start. ``make build`` therefore holds the lock
inside a real environment operation, and a second direct Make invocation must
reach acquisition without running its own consumer. The fixture uses the
disposable worktree so the checkout's real lock is never part of the test.
"""

from __future__ import annotations

import os
import signal
import typing as typ

import pytest

from tests.helpers.environment_lock_support import (
    FakeUv,
    GuardOptions,
    MakeOptions,
    base_environment,
    make_worktree,
    owned_process,
    read_until,
    run_guard,
    spawn_guard,
    start_make,
    wait_process,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth
    import subprocess

    type HolderFactory = cabc.Callable[
        [pth.Path, FakeUv, dict[str, str]],
        subprocess.Popen[bytes],
    ]

posix_only = pytest.mark.skipif(
    os.name == "nt",
    reason="the fixture uses POSIX FIFOs, process groups, and a bash-style shell",
)


def _environment(fake: FakeUv, *, block_first: bool, status: int = 0) -> dict[str, str]:
    """Return a fixture environment carrying the fake uv's coordination."""
    return base_environment(
        extra=fake.environment(block_first=block_first, status=status)
    )


def _sentinel_environment(root: pth.Path) -> pth.Path:
    """Create the project environment the contender must leave untouched."""
    environment = root / ".venv"
    environment.mkdir()
    marker = environment / "keep"
    marker.write_text("present", encoding="utf-8")
    # Make compares mtimes; the project file must be newer than the environment
    # so the .venv recipe is selected without relying on -B.
    os.utime(root / "pyproject.toml", None)
    return marker


def _require_success(
    process: subprocess.Popen[bytes],
    label: str,
) -> tuple[str, str]:
    """Wait for a fixture process and require a zero exit status."""
    status, out, err = wait_process(process, kill_group=True)
    assert status == 0, f"{label} must finish after release: {err}"
    return out, err


def _assert_clean_waits_for_holder(
    tmp_path: pth.Path,
    *,
    holder: HolderFactory,
    label: str,
) -> None:
    """Require clean to wait for the supplied environment owner."""
    root = make_worktree(tmp_path)
    sentinel = _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=True)
        process = holder(root, fake, environment)
        with owned_process(process, kill_group=True):
            fake.event.read_until("started")

            contender = start_make(
                root,
                ["clean"],
                options=MakeOptions(fake_uv=fake, env=environment),
            )
            with owned_process(contender, kill_group=True):
                assert contender.stderr is not None, (
                    "the contender must expose its contention diagnostic"
                )
                read_until(contender.stderr.fileno(), "waiting up to")
                assert sentinel.exists(), "the holder must keep the environment intact"
                assert len(fake.invocations()) == 1, (
                    f"the contender must not invoke uv: {fake.invocations()}"
                )

                fake.release.write("x")
                _require_success(process, label)
                _require_success(contender, "make clean")

    assert not (root / ".venv").exists(), "clean must remove .venv once it owns it"


@posix_only
def test_make_writer_blocks_a_clean_until_release(tmp_path: pth.Path) -> None:
    """A second direct Make invocation waits and leaves .venv untouched."""
    _assert_clean_waits_for_holder(
        tmp_path,
        holder=lambda root, fake, environment: start_make(
            root,
            ["build"],
            options=MakeOptions(fake_uv=fake, env=environment),
        ),
        label="make build",
    )


@posix_only
def test_make_consumer_waits_behind_a_make_writer(tmp_path: pth.Path) -> None:
    """A second direct Make consumer cannot enter while a Make writer runs."""
    root = make_worktree(tmp_path)
    sentinel = _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=True)
        holder = start_make(
            root,
            ["build"],
            options=MakeOptions(fake_uv=fake, env=environment),
        )
        with owned_process(holder, kill_group=True):
            fake.event.read_until("started")

            contender = start_make(
                root,
                ["typecheck"],
                options=MakeOptions(fake_uv=fake, env=environment),
            )
            with owned_process(contender, kill_group=True):
                assert contender.stderr is not None, (
                    "the consumer must expose its contention diagnostic"
                )
                read_until(contender.stderr.fileno(), "waiting up to")
                assert sentinel.exists(), (
                    "the writer must keep the environment intact while it runs"
                )
                assert len(fake.invocations()) == 1, (
                    "the consumer must not start an environment operation "
                    f"while the writer holds the lock: {fake.invocations()}"
                )

                fake.release.write("x")
                _require_success(holder, "make build")
                _require_success(contender, "make typecheck")

    assert (root / ".venv" / "keep").exists(), (
        "the consumer must not replace the environment the writer used"
    )


@posix_only
def test_two_make_builds_serialize(tmp_path: pth.Path) -> None:
    """Two writers cannot decide and replace the environment concurrently."""
    root = make_worktree(tmp_path)
    sentinel = _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=True)
        holder = start_make(
            root,
            ["build"],
            options=MakeOptions(fake_uv=fake, env=environment),
        )
        with owned_process(holder, kill_group=True):
            fake.event.read_until("started")

            contender = start_make(
                root,
                ["build"],
                options=MakeOptions(fake_uv=fake, env=environment),
            )
            with owned_process(contender, kill_group=True):
                assert contender.stderr is not None, (
                    "the second build must expose its contention diagnostic"
                )
                read_until(contender.stderr.fileno(), "waiting up to")
                assert sentinel.exists(), (
                    "the holder must keep the environment intact while it runs"
                )
                assert len(fake.invocations()) == 1, (
                    "the second build must not decide freshness or invoke uv "
                    f"before the lock: {fake.invocations()}"
                )

                fake.release.write("x")
                _require_success(holder, "the first make build")
                _require_success(contender, "the second make build")

    assert (root / ".venv" / "keep").exists(), (
        "the serialized builds must not replace the prepared environment"
    )


@posix_only
def test_make_consumer_blocks_a_make_writer(tmp_path: pth.Path) -> None:
    """A writer cannot enter while a Make consumer holds the environment."""
    root = make_worktree(tmp_path)
    sentinel = _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=True)
        holder = start_make(
            root,
            ["typecheck"],
            options=MakeOptions(fake_uv=fake, env=environment),
        )
        with owned_process(holder, kill_group=True):
            fake.event.read_until("started")

            contender = start_make(
                root,
                ["build"],
                options=MakeOptions(fake_uv=fake, env=environment),
            )
            with owned_process(contender, kill_group=True):
                assert contender.stderr is not None, (
                    "the writer must expose its contention diagnostic"
                )
                read_until(contender.stderr.fileno(), "waiting up to")
                assert sentinel.exists(), (
                    "the consumer must keep the environment intact while it runs"
                )
                assert len(fake.invocations()) == 1, (
                    "the writer must not invoke uv while the consumer holds the "
                    f"lock: {fake.invocations()}"
                )

                fake.release.write("x")
                _require_success(holder, "make typecheck")
                _require_success(contender, "make build")

    assert (root / ".venv" / "keep").exists(), (
        "the consumer's environment must survive the writer"
    )


@posix_only
def test_make_writer_blocks_a_consumer_until_release(tmp_path: pth.Path) -> None:
    """A writer cannot enter while a guarded consumer is active."""
    _assert_clean_waits_for_holder(
        tmp_path,
        holder=lambda root, fake, environment: spawn_guard(
            root,
            [str(fake.executable), "run", "pytest"],
            options=GuardOptions(env=environment, start_new_session=True),
        ),
        label="the consumer",
    )


@posix_only
def test_make_failure_status_propagates(tmp_path: pth.Path) -> None:
    """A failing guarded uv invocation fails the direct Make invocation."""
    root = make_worktree(tmp_path)
    _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=False, status=7)
        holder = start_make(
            root,
            ["build"],
            options=MakeOptions(fake_uv=fake, env=environment),
        )
    status, _out, err = wait_process(holder, kill_group=True)
    assert status != 0, "a failed environment operation must fail make"
    assert "Error 7" in err, f"the fake uv's status must reach make's diagnostic: {err}"


@posix_only
def test_an_interrupted_holder_releases_the_lock(tmp_path: pth.Path) -> None:
    """A terminated writer does not leave the worktree permanently owned."""
    root = make_worktree(tmp_path)
    _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=True)
        holder = start_make(
            root,
            ["build"],
            options=MakeOptions(fake_uv=fake, env=environment),
        )
        with owned_process(holder, kill_group=True):
            fake.event.read_until("started")
            os.killpg(os.getpgid(holder.pid), signal.SIGTERM)
            wait_process(holder, kill_group=True)

            probe = run_guard(root, ["true"], options=GuardOptions(timeout=10))
            assert probe.returncode == 0, (
                "a later gate must acquire the lock after the holder is terminated: "
                f"{probe.stderr}"
            )
