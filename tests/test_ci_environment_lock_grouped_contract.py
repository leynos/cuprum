"""Prove the grouped launcher validates the inherited environment.

A grouped recipe runs a shell script that invokes uv itself, so the launcher
cannot parse its argv as uv's. It must still refuse a foreign project
environment or working directory. The other policy contracts live in
`test_ci_environment_lock_policy_contract.py`.
"""

from __future__ import annotations

import typing as typ

import pytest

from scripts import environment_lock as guard
from tests.helpers.environment_lock_fixture import make_guard_worktree

if typ.TYPE_CHECKING:
    import pathlib as pth


def test_a_grouped_command_cannot_bypass_redirection(tmp_path: pth.Path) -> None:
    """A guarded shell script still rejects a foreign project environment."""
    root = make_guard_worktree(tmp_path)
    with pytest.raises(guard.ConfigurationError, match=r"UV_PROJECT_ENVIRONMENT"):
        guard.require_shared_environment(
            ["sh", "-c", "uv sync"],
            {"UV_PROJECT_ENVIRONMENT": str(tmp_path / "foreign-venv")},
            root,
            options=guard.PolicyOptions(cwd=root, grouped=True),
        )
    guard.require_shared_environment(
        ["sh", "-c", "uv sync"],
        {},
        root,
        options=guard.PolicyOptions(cwd=root, grouped=True),
    )
