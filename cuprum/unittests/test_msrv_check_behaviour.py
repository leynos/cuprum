"""Run the real `make msrv-check` recipe against small broken workspaces.

Cargo refuses both faults before it compiles anything, so these tests cost no
build. CI's own "Verify Rust MSRV" step is the passing case.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - controlled test argv.
import typing as typ

import pytest

from tests.helpers.docs import repo_root

if typ.TYPE_CHECKING:
    from pathlib import Path

WORKSPACE = """\
[workspace]
members = ["app"]
resolver = "2"
"""
APP = """\
[package]
name = "app"
version = "0.1.0"
edition = "2021"
"""
APP_LOCK = """\
version = 3

[[package]]
name = "app"
version = "0.1.0"
"""
NEWER_LOCK = """\
dependencies = [
 "newer",
]

[[package]]
name = "newer"
version = "0.1.0"
"""


@pytest.fixture
def workspace_needing_newer_rust(tmp_path: Path) -> Path:
    """Create a locked workspace whose test dependency needs a future compiler."""
    workspace = tmp_path / "rust"
    newer = tmp_path / "newer"
    for package in (workspace / "app", newer):
        (package / "src").mkdir(parents=True)
        (package / "src" / "lib.rs").touch()
    (workspace / "Cargo.toml").write_text(WORKSPACE, encoding="utf-8")
    (workspace / "Cargo.lock").write_text(APP_LOCK + NEWER_LOCK, encoding="utf-8")
    (workspace / "app" / "Cargo.toml").write_text(
        f'{APP}\n[dev-dependencies]\nnewer = {{ path = "../../newer" }}\n',
        encoding="utf-8",
    )
    (newer / "Cargo.toml").write_text(
        APP.replace('"app"', '"newer"') + 'rust-version = "1.9999"\n',
        encoding="utf-8",
    )
    return workspace


def _msrv_check(workspace: Path) -> subprocess.CompletedProcess[str]:
    """Run the recipe on a workspace, or skip where its compiler is absent."""
    make = shutil.which("make")
    if make is None or shutil.which("rustup") is None:
        pytest.skip("the MSRV recipe requires GNU Make and rustup")
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed Make argv.
        [make, "msrv-check", f"RUST_DIR={workspace}"],
        capture_output=True,
        check=False,
        cwd=repo_root(),
        env={**os.environ, "CARGO_TERM_COLOR": "never", "MAKEFLAGS": ""},
        text=True,
        timeout=60,
    )
    if "is not installed" in completed.stderr:
        pytest.skip("the MSRV toolchain is not installed")
    return completed


def test_a_test_dependency_needing_newer_rust_is_named(
    workspace_needing_newer_rust: Path,
) -> None:
    """The check covers dev-dependencies and names the one that is too new."""
    completed = _msrv_check(workspace_needing_newer_rust)

    assert completed.returncode != 0, "an unsupported dependency was accepted"
    assert "newer@0.1.0 requires rustc 1.9999" in completed.stderr, completed.stderr


def test_an_outdated_lockfile_fails_and_is_left_alone(
    workspace_needing_newer_rust: Path,
) -> None:
    """The check judges the committed dependencies, never a fresh resolution."""
    lockfile = workspace_needing_newer_rust / "Cargo.lock"
    lockfile.write_text(APP_LOCK, encoding="utf-8")

    completed = _msrv_check(workspace_needing_newer_rust)

    assert completed.returncode != 0, "an outdated lockfile was accepted"
    assert "--locked" in completed.stderr, completed.stderr
    assert lockfile.read_text(encoding="utf-8") == APP_LOCK, "the lockfile changed"
