"""Prove direct Make invocations acquire the worktree environment lock.

A disposable worktree contains the real Makefile and guard plus a fake ``uv``
that blocks after announcing its start. ``make build`` therefore holds the lock
inside a real environment operation, and a second direct Make invocation must
reach acquisition without running its own consumer. The fixture uses the
disposable worktree so the checkout's real lock is never part of the test.
"""

from __future__ import annotations

import dataclasses as dc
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


def _environment(
    fake: FakeUv,
    *,
    block_first: bool,
    status: int = 0,
    block_match: str = "",
) -> dict[str, str]:
    """Return a fixture environment carrying the fake uv's coordination."""
    return base_environment(
        extra=fake.environment(
            block_first=block_first,
            status=status,
            block_match=block_match,
        )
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
    prepare: cabc.Callable[[FakeUv, dict[str, str]], dict[str, str]] | None = None,
) -> None:
    """Require clean to wait for the supplied environment owner."""
    root = make_worktree(tmp_path)
    sentinel = _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=True)
        if prepare is not None:
            environment = prepare(fake, environment)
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


@dc.dataclass(frozen=True, slots=True)
class _SerializationTargets:
    """One holder/contender pair and how the holder announces it started."""

    holder_target: str
    contender_target: str
    holder_args: tuple[str, ...] = ()
    contender_args: tuple[str, ...] = ()
    holder_block_match: str | None = None
    holder_invocations: int = 1


@dc.dataclass(frozen=True, slots=True)
class _SerializationCase:
    """One serialization case and the paths its assertions need."""

    root: pth.Path
    fake: FakeUv
    sentinel: pth.Path
    targets: _SerializationTargets


def _assert_contender_waits(
    case: _SerializationCase,
    holder: subprocess.Popen[bytes],
    contender: subprocess.Popen[bytes],
) -> None:
    """Require the contender to wait, then release and reap both processes."""
    assert contender.stderr is not None, (
        "the contender must expose its contention diagnostic"
    )
    read_until(contender.stderr.fileno(), "waiting up to")
    assert case.sentinel.exists(), (
        "the holder must keep the environment intact while it runs"
    )
    assert len(case.fake.invocations()) == case.targets.holder_invocations, (
        "the contender must not decide freshness or invoke uv "
        f"before the lock: {case.fake.invocations()}"
    )
    case.fake.release.write("x")
    _require_success(holder, f"make {case.targets.holder_target}")
    _require_success(contender, f"make {case.targets.contender_target}")


def _check_serialized_targets(case: _SerializationCase) -> None:
    """Start both targets, require the wait, then release and reap them."""
    match = case.targets.holder_block_match
    environment = _environment(
        case.fake,
        block_first=match is None,
        block_match=match or "",
    )
    holder = start_make(
        case.root,
        [case.targets.holder_target],
        options=MakeOptions(
            fake_uv=case.fake,
            env=environment,
            extra_args=case.targets.holder_args,
        ),
    )
    with owned_process(holder, kill_group=True):
        case.fake.event.read_until("started")
        contender = start_make(
            case.root,
            [case.targets.contender_target],
            options=MakeOptions(
                fake_uv=case.fake,
                env=environment,
                extra_args=case.targets.contender_args,
            ),
        )
        with owned_process(contender, kill_group=True):
            _assert_contender_waits(case, holder, contender)


def _assert_make_targets_serialize(
    tmp_path: pth.Path,
    targets: _SerializationTargets,
) -> None:
    """Require one direct Make target to wait behind another and leave .venv."""
    root = make_worktree(tmp_path)
    sentinel = _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    case = _SerializationCase(
        root=root,
        fake=fake,
        sentinel=sentinel,
        targets=targets,
    )
    with fake.event, fake.release:
        _check_serialized_targets(case)
    assert (root / ".venv" / "keep").exists(), (
        "the serialized targets must not replace the prepared environment"
    )


_SERIALIZATION_TARGETS = [
    pytest.param(
        _SerializationTargets(
            "build",
            "typecheck",
            contender_args=("-o", "build"),
        ),
        id="writer-then-consumer",
    ),
    pytest.param(
        _SerializationTargets("build", "build"),
        id="writer-then-writer",
    ),
    pytest.param(
        _SerializationTargets(
            "typecheck",
            "build",
            holder_args=("-o", "build"),
            holder_block_match="check --python .venv",
            holder_invocations=3,
        ),
        id="consumer-then-writer",
    ),
]


@posix_only
@pytest.mark.parametrize("targets", _SERIALIZATION_TARGETS)
def test_make_targets_serialize_on_the_environment(
    tmp_path: pth.Path,
    targets: _SerializationTargets,
) -> None:
    """Two direct Make targets take turns on the environment in either role."""
    _assert_make_targets_serialize(tmp_path, targets)


def test_a_skipped_build_reaches_the_typecheck_consumer(tmp_path: pth.Path) -> None:
    """With build skipped, the contender runs the typecheck script itself."""
    root = make_worktree(tmp_path)
    _sentinel_environment(root)
    fake = FakeUv.create(tmp_path)
    with fake.event, fake.release:
        environment = _environment(fake, block_first=False)
        completed = start_make(
            root,
            ["typecheck"],
            options=MakeOptions(
                fake_uv=fake,
                env=environment,
                extra_args=("-o", "build"),
            ),
        )
        status, _out, err = wait_process(completed, kill_group=True)
    assert status == 0, f"the typecheck consumer must run: {err}"
    invocations = fake.invocations()
    assert invocations, "the typecheck consumer must invoke uv"
    assert not any("venv" in invocation for invocation in invocations), (
        f"the skipped build must not create the environment: {invocations}"
    )
    assert any(
        part.startswith("ty==") for invocation in invocations for part in invocation
    ), f"the typecheck consumer must run ty: {invocations}"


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


def _with_fake_python(
    fake: FakeUv,
    environment: dict[str, str],
) -> dict[str, str]:
    """Expose the coordination double as ``python`` ahead of the host PATH."""
    alias = fake.executable.with_name("python")
    alias.write_bytes(fake.executable.read_bytes())
    alias.chmod(0o755)
    updated = dict(environment)
    updated["PATH"] = f"{alias.parent}{os.pathsep}{updated.get('PATH', '')}"
    return updated


@posix_only
def test_build_release_blocks_a_clean_until_release(tmp_path: pth.Path) -> None:
    """The release build owns the interpreter it runs from the project env."""
    _assert_clean_waits_for_holder(
        tmp_path,
        holder=lambda root, fake, environment: start_make(
            root,
            ["build-release"],
            options=MakeOptions(fake_uv=fake, env=environment),
        ),
        label="make build-release",
        prepare=_with_fake_python,
    )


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
