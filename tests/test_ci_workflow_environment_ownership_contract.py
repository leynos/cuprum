"""Keep hosted workflow project-uv steps inside the ownership model.

The Makefile contract lives in
`tests/test_ci_environment_ownership_contract.py`. This module reads the
workflow `run` scripts and the wheel-verification steps, so a hosted entrypoint
cannot reach the project environment without the launcher.
"""

from __future__ import annotations

import pathlib as pth
import typing as typ

import pytest
import yaml

from tests.helpers.workflow_shell import script_commands

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = pth.Path(__file__).resolve().parents[1]
_WORKFLOWS = (
    ".github/workflows/ci.yml",
    ".github/workflows/macos-lifecycle.yml",
    ".github/workflows/rust-boundaries.yml",
    ".github/workflows/loom.yml",
)
_PROJECT_UV_SUBCOMMANDS = frozenset({"add", "lock", "remove", "run", "sync", "venv"})


def _is_project_uv(program: str, arguments: cabc.Sequence[str]) -> bool:
    """Return whether one shell command invokes uv against the project.

    A leading global option can hide the subcommand, so such a form is refused
    rather than guessed at. The contract then fails closed instead of accepting
    a step it cannot classify.

    Returns
    -------
    bool
        Whether the command is a project uv operation, or a uv invocation the
        contract cannot classify.
    """
    if pth.PurePath(program).name.lower().removesuffix(".exe") != "uv":
        return False
    if not arguments:
        return False
    subcommand = arguments[0]
    return subcommand in _PROJECT_UV_SUBCOMMANDS or subcommand.startswith("-")


def _unguarded_project_uv_commands(script: str) -> cabc.Iterator[str]:
    """Yield the project uv commands a workflow script runs without the guard."""
    for program, arguments in script_commands(script):
        if _is_project_uv(program, arguments):
            yield " ".join((program, *arguments))


def _job_run_scripts(job: object) -> cabc.Iterator[str]:
    """Yield every `run` script declared by one workflow job."""
    if not isinstance(job, dict):
        return
    for step in job.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("run"), str):
            yield typ.cast("str", step["run"])


def _workflow_scripts(path: pth.Path) -> cabc.Iterator[str]:
    """Yield every `run` script in a workflow file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = data.get("jobs") or {}
    for job in jobs.values():
        yield from _job_run_scripts(job)


def test_workflows_wrap_direct_project_uv_commands() -> None:
    """A hosted gate cannot reach the project environment outside the guard."""
    offenders = [
        f"{relative}: {command}"
        for relative in _WORKFLOWS
        for script in _workflow_scripts(ROOT / relative)
        for command in _unguarded_project_uv_commands(script)
    ]
    assert not offenders, "unguarded project uv commands in workflows:\n" + "\n".join(
        offenders
    )


def test_a_project_uv_command_behind_global_options_is_reported() -> None:
    """A global option must not hide a project subcommand from the contract."""
    assert list(_unguarded_project_uv_commands("uv --project . sync")) == [
        "uv --project . sync"
    ], "a project uv command with global options must be reported"


@pytest.mark.parametrize(
    "script",
    [
        "env UV_PYTHON=3.13 uv sync",
        "env -u VIRTUAL_ENV uv sync",
        "env -i -- uv sync",
    ],
)
def test_an_env_wrapped_project_uv_command_is_reported(script: str) -> None:
    """An env wrapper must not hide the command it runs."""
    assert list(_unguarded_project_uv_commands(script)) == ["uv sync"], (
        f"a project uv command behind env must be reported: {script}"
    )


@pytest.mark.parametrize("option", ["-Q", "-S"])
def test_an_unknown_env_option_is_refused(option: str) -> None:
    """An env option the helper cannot parse must not hide the program."""
    with pytest.raises(ValueError, match=r"unsupported env option"):
        list(_unguarded_project_uv_commands(f"env {option} 'uv sync'"))


def test_a_guarded_project_uv_command_is_accepted() -> None:
    """The launcher owns every uv command after its ``--`` separator."""
    script = (
        'python3 "${GITHUB_WORKSPACE}/scripts/environment_lock.py" '
        '--worktree "${GITHUB_WORKSPACE}" -- uv --project . sync'
    )
    assert not list(_unguarded_project_uv_commands(script)), (
        "a guarded uv command must not be reported"
    )


def test_a_uv_tool_command_is_not_a_project_operation() -> None:
    """Tool and build routes use their own environments and are allowed."""
    assert not list(_unguarded_project_uv_commands('uv tool install "mbake==1.9.1"')), (
        "a uv tool command must not be treated as a project operation"
    )


def test_the_known_hosted_project_uv_steps_are_wrapped() -> None:
    """The direct project steps that existed when the model was adopted stay wrapped."""
    expected = {
        ".github/workflows/macos-lifecycle.yml": 2,
        ".github/workflows/rust-boundaries.yml": 1,
        ".github/workflows/loom.yml": 1,
        ".github/workflows/ci.yml": 2,
    }
    for relative, count in expected.items():
        text = (ROOT / relative).read_text(encoding="utf-8")
        found = text.count("environment_lock.py")
        assert found >= count, (
            f"{relative} must route at least {count} project uv steps through "
            f"the guard; found {found}"
        )


def test_wheel_verification_uses_a_disposable_environment() -> None:
    """Wheel verification must not create the checkout's project environment."""
    text = (ROOT / ".github/workflows/build-wheels.yml").read_text(encoding="utf-8")
    assert "python -m venv .venv" not in text, (
        "wheel verification must not create the checkout .venv"
    )
    assert ".venv-newest" not in text, (
        "wheel verification must not create a checkout .venv-newest"
    )
    assert "mktemp -d" in text, "wheel verification must use a unique directory"
    assert "trap" in text, "the temporary environment must be cleaned up"
