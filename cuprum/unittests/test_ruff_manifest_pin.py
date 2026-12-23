"""Verify Ruff's Make default is resolved from ``pyproject.toml`` lazily.

The Makefile no longer carries a Ruff version literal. Its ``?=`` default runs
the host interpreter through the standard-library reader, so the manifest dev
group is the only maintained declaration. These tests exercise the reader and
the Make expansion boundary: the default honours the manifest, fails clearly
when the declaration cannot be read, is bypassed by an override, and is not
consulted for a target that never expands ``$(RUFF)``.
"""

from __future__ import annotations

import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed local Make argv.
import sys
import typing as typ

import pytest

from cuprum.unittests._tool_pin_support import read_pyproject_pin
from scripts import tool_pins
from tests.helpers.docs import repo_root

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

#: The files a dry-run Make parse reads, and the scripts the Ruff lookup needs.
_MAKEFILE_INPUTS = (
    "Makefile",
    "pyproject.toml",
    "uv.lock",
    "tools/mold/VERSION",
    "tools/dev-fast/config.toml",
    "scripts/read_tool_pin.py",
    "scripts/tool_pins.py",
    "scripts/tool_pin_sites.py",
    "scripts/environment_lock.py",
    "scripts/environment_lock_backend.py",
    "scripts/environment_lock_execution.py",
    "scripts/environment_lock_holder.py",
    "scripts/environment_lock_marker.py",
    "scripts/environment_lock_policy.py",
    "scripts/environment_lock_request.py",
    "scripts/environment_lock_supervise.py",
    "scripts/environment_lock_win32.py",
    "scripts/environment_lock_windows.py",
)


def _copy_make_tree(destination: Path) -> Path:
    """Copy the Make parse inputs into an isolated fixture repository."""
    source = repo_root()
    for relative in _MAKEFILE_INPUTS:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    return destination


def _make(
    root: Path,
    *arguments: str,
    environment: cabc.Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a fixed Make invocation in a fixture repository."""
    make = shutil.which("make")
    assert make is not None, "the Makefile contract requires make on PATH"
    # The child has no inherited PATH, so name the interpreter running these
    # tests explicitly; a caller may still override it.
    child_environment = {"UV_GUARD_PYTHON": sys.executable}
    child_environment.update(environment or {})
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [make, "--dry-run", *arguments],
        check=False,
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        env=child_environment,
    )


def test_the_single_tool_lookup_returns_the_canonical_pin() -> None:
    """The Make reader and the full pin map share one exact declaration."""
    root = repo_root()
    declared = read_pyproject_pin(root, "ruff")

    assert tool_pins.canonical_pin(root, "ruff") == declared, (
        "the single-tool lookup must return the canonical Ruff pin"
    )
    assert tool_pins.canonical_pins(root)["ruff"] == declared, (
        "the full pin map must agree with the single-tool lookup"
    )


def test_the_single_tool_lookup_refuses_an_unknown_tool(tmp_path: Path) -> None:
    """A tool outside the canonical set is a named error, not a guess."""
    _copy_make_tree(tmp_path)

    with pytest.raises(tool_pins.PinError, match="not a canonical tool pin"):
        tool_pins.canonical_pin(tmp_path, "not-a-tool")


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        (
            lambda pin: None,
            "exactly one ruff requirement",
        ),
        (
            lambda pin: f'"ruff>={pin}"',
            "exact 'ruff==X.Y.Z' release",
        ),
    ],
    ids=["missing", "range"],
)
def test_the_reader_reports_a_malformed_manifest_pin(
    tmp_path: Path,
    replacement: cabc.Callable[[str], str | None],
    message: str,
) -> None:
    """Missing or inexact declarations fail through the shared parser."""
    root = _copy_make_tree(tmp_path)
    pyproject = root / "pyproject.toml"
    body = pyproject.read_text(encoding="utf-8")
    pin = read_pyproject_pin(root, "ruff")
    replaced = replacement(pin)
    if replaced is None:
        declaration = f'    "ruff=={pin}",\n'
        assert declaration in body, "fixture must contain the Ruff declaration"
        body = body.replace(declaration, "")
    else:
        body = body.replace(f'"ruff=={pin}"', replaced)
    pyproject.write_text(body, encoding="utf-8")

    with pytest.raises(tool_pins.PinError, match=message):
        tool_pins.canonical_pin(root, "ruff")


def test_the_ruff_reader_script_prints_the_canonical_pin() -> None:
    """The CLI the Makefile invokes prints only the version."""
    root = repo_root()
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [
            sys.executable,
            str(root / "scripts" / "read_tool_pin.py"),
            "--root",
            str(root),
            "ruff",
        ],
        check=False,
        capture_output=True,
        encoding="utf-8",
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == read_pyproject_pin(root, "ruff"), (
        "the reader must print the canonical Ruff pin"
    )


def test_the_reader_names_the_host_interpreter_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A host older than Python 3.11 fails clearly before importing tomllib."""
    from scripts import read_tool_pin

    monkeypatch.setattr(sys, "version_info", (3, 10, 0, "final", 0))
    status = read_tool_pin.main(["ruff"])
    captured = capsys.readouterr()

    assert status == 1, "an unsupported host interpreter must fail the lookup"
    assert "Python 3.11" in captured.err, (
        f"the diagnostic must name the supported interpreter: {captured.err}"
    )
    assert "UV_GUARD_PYTHON" in captured.err, (
        f"the diagnostic must name the override: {captured.err}"
    )
    assert not captured.out, "no pin must be printed by an unsupported host"


def test_the_make_default_selects_the_manifest_pin() -> None:
    """``make -n check-fmt`` selects the manifest pin."""
    root = repo_root()
    completed = _make(root, "check-fmt")

    assert completed.returncode == 0, completed.stderr
    assert f"ruff=={read_pyproject_pin(root, 'ruff')}" in completed.stdout, (
        "the default Ruff command must carry the manifest pin"
    )


def test_the_reader_script_runs_without_site_packages_or_path_tools() -> None:
    """The Make-time lookup needs only the isolated standard library."""
    root = repo_root()
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [
            sys.executable,
            "-I",
            "-S",
            str(root / "scripts" / "read_tool_pin.py"),
            "--root",
            str(root),
            "ruff",
        ],
        check=False,
        capture_output=True,
        encoding="utf-8",
        env={"PATH": ""},
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == read_pyproject_pin(root, "ruff"), (
        "the stdlib-only reader must print the canonical Ruff pin"
    )


def test_a_malformed_manifest_pin_fails_before_ruff_runs(tmp_path: Path) -> None:
    """An unreadable declaration names its cause instead of running Ruff."""
    root = _copy_make_tree(tmp_path)
    pyproject = root / "pyproject.toml"
    pin = read_pyproject_pin(root, "ruff")
    body = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(
        body.replace(f'"ruff=={pin}"', f'"ruff>={pin}"'), encoding="utf-8"
    )

    completed = _make(root, "check-fmt")

    assert completed.returncode != 0, "a malformed manifest pin must fail Make"
    assert "ruff" in completed.stderr, completed.stderr
    assert "pyproject.toml" in completed.stderr, (
        f"the diagnostic must name the manifest: {completed.stderr}"
    )
    assert "uv tool run" not in completed.stdout, (
        "Make must fail before expanding any Ruff command"
    )


def test_an_override_and_an_unrelated_target_skip_the_lookup(tmp_path: Path) -> None:
    """An explicit override and a non-Ruff target never read the manifest."""
    root = _copy_make_tree(tmp_path)
    pyproject = root / "pyproject.toml"
    pin = read_pyproject_pin(root, "ruff")
    body = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(
        body.replace(f'"ruff=={pin}"', f'"ruff>={pin}"'), encoding="utf-8"
    )

    override = _make(root, "check-fmt", "RUFF_VERSION=9.9.9")
    unrelated = _make(root, "help")

    assert override.returncode == 0, override.stderr
    assert "ruff==9.9.9" in override.stdout, override.stdout
    assert unrelated.returncode == 0, unrelated.stderr
