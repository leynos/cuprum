"""Keep hosted workflow project-uv steps inside the ownership model.

The Makefile contract lives in
`tests/test_ci_environment_ownership_contract.py`. This module reads the
workflow `run` scripts and the wheel-verification steps, so a hosted entrypoint
cannot reach the project environment without the launcher.
"""

from __future__ import annotations

import pathlib as pth
import typing as typ

import yaml

from tests.helpers.workflow_shell import script_runs_command

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = pth.Path(__file__).resolve().parents[1]
_WORKFLOWS = (
    ".github/workflows/ci.yml",
    ".github/workflows/macos-lifecycle.yml",
    ".github/workflows/rust-boundaries.yml",
    ".github/workflows/loom.yml",
)
_PROJECT_UV_COMMANDS = (
    "uv run",
    "uv sync",
    "uv venv",
    "uv lock",
    "uv add",
    "uv remove",
)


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
        for command in _PROJECT_UV_COMMANDS
        if script_runs_command(script, command)
    ]
    assert not offenders, "unguarded project uv commands in workflows:\n" + "\n".join(
        offenders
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
