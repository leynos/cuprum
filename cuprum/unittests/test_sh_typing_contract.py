"""Static-check contract tests for the ``sh.make`` builder signature.

The positive half of the contract lives in
``cuprum/unittests/typing_fixtures/`` and is checked as ordinary source by the
repository-wide ``make typecheck`` run. This module covers the negative half:
calls and stream uses the checker must reject. They cannot live in the
repository, because a file that fails the checker fails the gate, so each one
is written to ``tmp_path`` and handed to ty in a subprocess.

The subprocess runs ty at the interpreter that is executing the tests
(``sys.prefix``), so it resolves ``cuprum`` from the same environment the rest
of the suite uses rather than from whatever the ambient ``PATH`` offers.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs the pinned checker on generated files.
import sys
import typing as typ
from pathlib import Path

import pytest

from cuprum.unittests._tool_pin_support import read_pyproject_pin

#: The repository root, two levels above this module (``cuprum/unittests``).
_REPO_ROOT = Path(__file__).resolve().parents[2]

#: The positive fixtures checked into the repository.
_VALID_FIXTURE = _REPO_ROOT / "cuprum" / "unittests" / "typing_fixtures"

#: Invalid snippets and the ty diagnostic codes each one must produce. Most
#: entries reject builder arguments; the captured-output cases pin the stream
#: types exposed by ``SafeCmd.run`` and ``run_sync``.
_INVALID_CALLS: typ.Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    "object-positional": ("b(object())", ("invalid-argument-type",)),
    "object-keyword": ("b(flag=object())", ("invalid-argument-type",)),
    "none-positional": ("b(None)", ("invalid-argument-type",)),
    "none-keyword": ("b(flag=None)", ("invalid-argument-type",)),
    "bytes-positional": ("b(b'raw')", ("invalid-argument-type",)),
    "list-positional": ("b(['a', 'b'])", ("invalid-argument-type",)),
    "bytes-path-like": (
        (
            "class BytesPath:\n"
            "    def __fspath__(self) -> bytes:\n"
            "        return b'raw'\n"
            "\n"
            "\n"
            "b(BytesPath())"
        ),
        ("invalid-argument-type",),
    ),
    "optional-output-assigned-to-str": (
        (
            "from cuprum.sh import RunOutputOptions\n"
            "result: str = b().run_sync(output=RunOutputOptions()).stdout"
        ),
        ("invalid-assignment",),
    ),
    "optional-output-string-method": (
        (
            "from cuprum.sh import RunOutputOptions\n"
            "b().run_sync(output=RunOutputOptions()).stdout.strip()"
        ),
        ("unresolved-attribute",),
    ),
    "live-reader-has-no-chunk-attribute": (
        (
            "async def f() -> None:\n"
            "    handle = await b().start_bytes()\n"
            "    handle.stdout.data"
        ),
        ("unresolved-attribute",),
    ),
    "live-result-is-not-text": (
        (
            "async def f() -> None:\n"
            "    handle = await b().start_bytes()\n"
            "    result: str = (await handle.wait()).stdout"
        ),
        ("invalid-assignment",),
    ),
    "drain-rejects-a-synchronous-consumer": (
        (
            "async def f() -> None:\n"
            "    handle = await b().start_bytes()\n"
            "    await handle.drain(stdout=lambda chunk: None)"
        ),
        ("invalid-argument-type",),
    ),
    "drain-closures-are-not-bytes": (
        (
            "async def f() -> None:\n"
            "    handle = await b().start_bytes()\n"
            "    payload: bytes = (await handle.drain()).stdout"
        ),
        ("invalid-assignment",),
    ),
    "live-chunk-data-is-bytes-not-text": (
        (
            "async def f() -> None:\n"
            "    handle = await b().start_bytes()\n"
            "    async for chunk in handle.stdout:\n"
            "        chunk.data.strip('x')"
        ),
        ("invalid-argument-type",),
    ),
    # The shared output views: a byte view's default must be bytes, and a
    # union of the two result families reaches text only through ``as_text``.
    # Written directly against the public exports rather than through a run so
    # the snippet needs no event loop.
    "byte-view-default-must-be-bytes": (
        (
            "from cuprum import BytesCommandResult\n"
            "BytesCommandResult(ECHO, (), 0, 1, b'x', b'').streams.stdout.value_or('t')"
        ),
        ("invalid-argument-type",),
    ),
    "union-view-is-not-text-without-projection": (
        (
            "import typing as typ\n"
            "from cuprum import BytesCommandResult, CommandResult, OutputStreams\n"
            "def f(result: CommandResult | BytesCommandResult) -> None:\n"
            "    views: OutputStreams[str] = result.streams"
        ),
        ("invalid-assignment",),
    ),
    "union-payload-is-not-text-without-projection": (
        (
            "import typing as typ\n"
            "from cuprum import BytesCommandResult, CommandResult\n"
            "def f(result: CommandResult | BytesCommandResult) -> None:\n"
            "    value: str | None = result.streams.stdout.value"
        ),
        ("invalid-assignment",),
    ),
}

_SNIPPET_HEADER = "from cuprum import ECHO, sh\n\nb = sh.make(ECHO)\n"


def _ty_executable() -> str:
    """Return the ty executable bound to the running interpreter's venv."""
    candidate = Path(sys.prefix) / "bin" / "ty"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("ty")
    assert found is not None, "ty must be available on PATH or in sys.prefix"
    return found


def _ty_environment(isolated_config_root: Path) -> dict[str, str]:
    """Return a child environment whose user-level ty config is owned here.

    `--config-file` overrides project and ancestor discovery but not user-level
    configuration, which ty still loads and merges. A contributor whose own
    `ty.toml` relaxed a rule would then silence the diagnostic these tests
    require, so both discovery roots are redirected at an empty directory:
    `XDG_CONFIG_HOME` for Linux and `HOME` for platforms that fall back to it.
    Pass-through of the rest of the environment keeps `PATH` and the venv.

    Returns
    -------
    dict[str, str]
        A copy of the current environment with both roots redirected.
    """
    environment = dict(os.environ)
    environment["XDG_CONFIG_HOME"] = str(isolated_config_root)
    environment["HOME"] = str(isolated_config_root)
    return environment


def _run_ty(workdir: Path) -> subprocess.CompletedProcess[str]:
    """Type-check ``workdir`` with the pinned ty and return the process result."""
    # ty adopts the nearest project configuration above its working directory.
    # These directories live under the system temporary directory, so without
    # a configuration of their own a stray `pyproject.toml` in a shared `/tmp`
    # becomes the project root and every call checks everything beneath it.
    # An empty `ty.toml` pins the root here and changes no setting.
    (workdir / "ty.toml").touch()
    isolated_config_root = workdir / ".ty-user-config"
    isolated_config_root.mkdir(exist_ok=True)
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv
        [
            _ty_executable(),
            "check",
            str(workdir),
            "--project",
            str(workdir),
            "--config-file",
            str(_VALID_FIXTURE / "ty.toml"),
            "--python",
            sys.prefix,
            "--output-format",
            "concise",
        ],
        shell=False,
        cwd=workdir,
        env=_ty_environment(isolated_config_root),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


@pytest.fixture
def fixture_copy(tmp_path: Path) -> Path:
    """Copy every positive typing fixture into an isolated directory."""
    target = tmp_path / "typing_fixtures"
    shutil.copytree(_VALID_FIXTURE, target)
    return target


def test_ty_is_available_to_the_suite() -> None:
    """The test harness can locate the ty executable it asserts against.

    The expected version is read from the canonical pin rather than written
    here, so bumping ty cannot leave this assertion certifying the old
    release.
    """
    expected = read_pyproject_pin(_REPO_ROOT, "ty")
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv
        [_ty_executable(), "--version"],
        shell=False,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, f"ty --version failed: {result.stderr}"
    reported = result.stdout.split()
    assert len(reported) >= 2, (
        f"ty --version must report its name and release, got {result.stdout!r}"
    )
    assert reported[1] == expected, (
        f"the suite must run against the pinned ty {expected}, "
        f"got {result.stdout.strip()!r}"
    )


def test_positive_fixtures_type_check_cleanly(fixture_copy: Path) -> None:
    """Every valid call and return type in the fixtures is accepted."""
    result = _run_ty(fixture_copy)

    assert result.returncode == 0, (
        f"the positive fixture must type-check cleanly:\n{result.stdout}"
    )
    assert "unresolved-import" not in result.stdout, (
        f"cuprum must resolve from sys.prefix, got:\n{result.stdout}"
    )


@pytest.mark.parametrize("name", sorted(_INVALID_CALLS), ids=sorted(_INVALID_CALLS))
def test_invalid_calls_are_rejected(name: str, tmp_path: Path) -> None:
    """Each invalid call or stream use reports its declared diagnostic."""
    snippet_body, expected_codes = _INVALID_CALLS[name]
    snippet = tmp_path / f"{name}.py"
    snippet.write_text(
        f"{_SNIPPET_HEADER}{snippet_body}\n",
        encoding="utf-8",
    )

    result = _run_ty(tmp_path)
    output = result.stdout + result.stderr

    assert result.returncode != 0, (
        f"ty must reject the {name} call, but it exited 0:\n{output}"
    )
    for code in expected_codes:
        assert code in output, f"ty must report {code} for {name}, got:\n{output}"
    assert f"{name}.py" in output, (
        f"the diagnostic must name the offending file, got:\n{output}"
    )
    assert "unresolved-import" not in output, (
        f"cuprum must resolve from sys.prefix, got:\n{output}"
    )


def test_an_ancestor_project_cannot_widen_the_check(tmp_path: Path) -> None:
    """A project configuration above the working directory is not adopted."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "ancestor"\nversion = "0"\n', encoding="utf-8"
    )
    (tmp_path / "ancestor_defect.py").write_text(
        "defect: int = 'not an int'\n", encoding="utf-8"
    )
    workdir = tmp_path / "nested"
    workdir.mkdir()
    (workdir / "clean.py").write_text("value: int = 1\n", encoding="utf-8")

    result = _run_ty(workdir)

    assert result.returncode == 0, (
        f"only the working directory may be checked, got:\n{result.stdout}"
    )
    assert "ancestor_defect" not in result.stdout, (
        f"a sibling of the working directory was checked:\n{result.stdout}"
    )


@pytest.mark.parametrize(
    ("call", "expected_code"),
    [("b('valid')", 0), ("b(object())", 1)],
    ids=["valid-call", "invalid-call"],
)
def test_checker_ignores_ancestor_project(
    tmp_path: Path, call: str, expected_code: int
) -> None:
    """Ancestor projects cannot add files or suppress fixture diagnostics."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "unrelated"\nversion = "0.0.0"\n'
        '[tool.ty.rules]\ninvalid-argument-type = "ignore"\n',
        encoding="utf-8",
    )
    (tmp_path / "unrelated.py").write_text("missing_ancestor_name\n", encoding="utf-8")
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    (fixture_dir / "call.py").write_text(f"{_SNIPPET_HEADER}{call}\n", encoding="utf-8")

    result = _run_ty(fixture_dir)
    output = result.stdout + result.stderr

    assert result.returncode == expected_code, output
    assert "unrelated.py" not in output, output
    assert "unresolved-import" not in output, output
    if expected_code:
        assert "invalid-argument-type" in output, output
        assert "call.py" in output, output


def test_a_hostile_user_configuration_cannot_suppress_a_diagnostic(
    tmp_path: Path,
) -> None:
    """A contributor's own `ty.toml` must not silence the required diagnostic.

    `--config-file` replaces project and ancestor discovery, but ty still loads
    and merges user-level configuration. Without the isolated child
    environment, a `ty.toml` here that ignores `invalid-argument-type` turns
    every invalid-call case in this module into a false pass.
    """
    hostile = tmp_path / "hostile-home"
    # ty follows `XDG_CONFIG_HOME` when it is set and `$HOME/.config` otherwise,
    # so write the hostile file to both discovery roots. The isolation below
    # redirects both, so covering both is what makes this regression meaningful.
    for config_root in (hostile, hostile / ".config"):
        (config_root / "ty").mkdir(parents=True)
        (config_root / "ty" / "ty.toml").write_text(
            '[rules]\ninvalid-argument-type = "ignore"\n', encoding="utf-8"
        )
    workdir = tmp_path / "call"
    workdir.mkdir()
    (workdir / "call.py").write_text(
        f"{_SNIPPET_HEADER}b(object())\n", encoding="utf-8"
    )

    (workdir / "ty.toml").touch()
    isolated = workdir / ".ty-user-config"
    isolated.mkdir()
    # Verify the probe is real before asserting the isolation: the hostile file
    # must suppress the diagnostic when ty is allowed to discover it.
    probe = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv
        [
            _ty_executable(),
            "check",
            str(workdir),
            "--project",
            str(workdir),
            "--config-file",
            str(_VALID_FIXTURE / "ty.toml"),
            "--python",
            sys.prefix,
            "--output-format",
            "concise",
        ],
        shell=False,
        cwd=workdir,
        env={**os.environ, "XDG_CONFIG_HOME": str(hostile), "HOME": str(hostile)},
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert probe.returncode == 0, (
        "the hostile configuration must suppress the diagnostic when it is "
        f"discoverable, else this regression proves nothing:\n{probe.stdout}"
    )

    # The helper's contract is the mechanism that defeats the probe above:
    # both discovery roots must point at the owned directory. Asserting this
    # directly is what makes the regression sensitive to a lost redirection,
    # since an inherited clean HOME would pass the run below by accident.
    child_environment = _ty_environment(isolated)
    for variable in ("XDG_CONFIG_HOME", "HOME"):
        assert child_environment[variable] == str(isolated), (
            f"{variable} must be redirected away from the user's own config, "
            f"got {child_environment[variable]!r}"
        )

    result = _run_ty(workdir)
    output = result.stdout + result.stderr
    assert result.returncode != 0, (
        f"the isolated run must still reject the call:\n{output}"
    )
    assert "invalid-argument-type" in output, (
        f"a hostile user configuration must not suppress the diagnostic:\n{output}"
    )
