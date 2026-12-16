"""End-to-end witnesses that an explicit relative path never becomes a lookup.

The defect these cases pin is not a string-shape mistake: it is a *different
executable running*. ``bind_executable(PROG, "./tool", allow_relative=True)``
is documented as selecting the file in the run's working directory, but
normalizing ``"./tool"`` to ``"tool"`` turned it into a bare name, which the
operating system resolves on ``PATH``. A test that only compares normalized
strings could pass while the wrong file still ran, so every witness here starts
a real child and reads what that child printed.

The controlled ``PATH`` names an executable with the *same basename* as the
local file. That is what makes the substitution observable: under the defect the
PATH file runs and prints its own marker; under the fix only the local file
runs. ``resolved_path`` is asserted too, because a consumer auditing which file
ran must be told the same target the child executed.

The negative witness removes the local file (and, on POSIX, substitutes a
non-executable file) and proves the PATH executable never starts: the PATH
script writes a sentinel when it runs, and the sentinel must stay absent.
"""

from __future__ import annotations

import os
import sys
import typing as typ
from pathlib import Path

import pytest

from cuprum import ScopeConfig, scoped, sh
from cuprum.catalogue import ProgramCatalogue
from cuprum.context.env_overlay import EnvMode
from cuprum.context.registration import bind_executable
from cuprum.program import Program
from cuprum.sh import ExecutionContext, RunOutputOptions

if typ.TYPE_CHECKING:
    from cuprum.sh import CommandResult

#: Basename shared by the local and the ``PATH`` executable. Identical names are
#: the whole point: only the namespace (path vs ``PATH``) can tell them apart.
_TOOL_NAME = "toolprobe"
_LOCAL_MARKER = "LOCAL-RELATIVE"
_PATH_MARKER = "PATH-MATCH"

# Report the marker and the path the interpreter was started as, so an
# assertion reads the child's own account rather than the parent's intention.
_SCRIPT = (
    "#!{interpreter}\nimport sys\nsys.stdout.write('{marker}:' + sys.argv[0] + '\\n')\n"
)

# A ``PATH`` decoy that also records that it ran. ``{sentinel}`` is the file
# whose existence proves the decoy started; ``{marker}`` is what it prints.
_SENTINEL_SCRIPT = (
    "#!{interpreter}\n"
    "import pathlib, sys\n"
    "pathlib.Path({sentinel!r}).write_text('ran', encoding='utf-8')\n"
    "sys.stdout.write('{marker}:' + sys.argv[0] + '\\n')\n"
)

# The substitution witnesses plant POSIX shell scripts as ``PATH`` decoys.
_requires_posix = pytest.mark.skipif(
    os.name != "posix",
    reason="the PATH-substitution witnesses plant POSIX shell scripts",
)


def _catalogue(program: Program, *, name: str) -> ProgramCatalogue:
    """Build a single-program catalogue that allowlists *program*."""
    return ProgramCatalogue.from_programs(program, name=name)


def _write_executable(path: Path, body: str, *, mode: int = 0o755) -> Path:
    """Write *body* to *path* and make it executable with *mode*."""
    path.write_text(body, encoding="utf-8")
    path.chmod(mode)
    return path


def _local_env(tmp_path: Path) -> tuple[Path, Path]:
    """Create the controlled working directory and ``PATH`` directory.

    Returns
    -------
    tuple[Path, Path]
        The working directory holding the local tool, and the directory that
        goes on the child's ``PATH``.
    """
    workdir = tmp_path / "work"
    pathdir = tmp_path / "pathbin"
    workdir.mkdir()
    pathdir.mkdir()
    return workdir, pathdir


def _bind_and_run(
    tool: Program,
    catalogue: ProgramCatalogue,
    *,
    pathdir: Path,
    cwd: str | None,
) -> CommandResult:
    """Bind *tool* to ``./toolprobe`` and run it in a controlled environment."""
    command = sh.make(tool, catalogue=catalogue)()
    context = ExecutionContext(
        env={"PATH": str(pathdir)},
        env_mode=EnvMode.OVERLAY,
        cwd=cwd,
    )
    with (
        scoped(ScopeConfig(allowlist=frozenset([tool]))),
        bind_executable(tool, f"./{_TOOL_NAME}", allow_relative=True),
    ):
        return command.run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=context,
        )


@_requires_posix
def test_an_explicit_relative_path_runs_the_local_file_not_the_path_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``cwd`` supplied: the local file runs and PATH is never consulted.

    This is the issue's original reproducer. The working directory holds a
    ``toolprobe`` printing :data:`_LOCAL_MARKER`; an earlier ``PATH`` directory
    holds a same-named one printing :data:`_PATH_MARKER`. With no ``cwd`` the
    run inherits the process directory, so the test changes into the controlled
    directory and binds ``./toolprobe``.

    The defect made the PATH file run, so the marker and the resolved path are
    both asserted: the marker names the file that ran, and the resolved path
    must denote the local file rather than the bare name that was searched for.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    local = _write_executable(
        workdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
    )
    _write_executable(
        pathdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="substitution-witness")

    result = _bind_and_run(program, catalogue, pathdir=pathdir, cwd=None)

    assert result.stdout == f"{_LOCAL_MARKER}:{result.resolved_path}\n", (
        f"the local executable must run; got {result.stdout!r} with resolved "
        f"path {result.resolved_path!r}"
    )
    assert _PATH_MARKER not in (result.stdout or ""), (
        f"the PATH executable must not run, got {result.stdout!r}"
    )
    assert result.resolved_path is not None, "a bound run must report its target"
    # ``resolved_path`` is the explicit relative spelling the child ran, so it
    # is resolved against the directory the child inherited — the working
    # directory this test changed into, not the parent's original.
    resolved = Path(result.resolved_path).resolve()
    assert resolved == local.resolve(), (
        f"the reported path must denote the local file, got {result.resolved_path!r}"
    )


@_requires_posix
def test_a_missing_explicit_target_fails_closed_without_running_the_path_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removed local file fails the run and the PATH executable never starts.

    With the local ``toolprobe`` deleted, an explicit ``./toolprobe`` names a
    file that does not exist. The run must fail through the ordinary launch
    error, and the ``PATH`` decoy must not run as a fallback. The decoy writes
    a sentinel when it starts, so "it never started" is a filesystem fact
    rather than an inference from absent output.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    sentinel = tmp_path / "path-decoy-ran"
    _write_executable(
        pathdir / _TOOL_NAME,
        _SENTINEL_SCRIPT.format(
            interpreter=sys.executable,
            sentinel=str(sentinel),
            marker=_PATH_MARKER,
        ),
    )
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="substitution-missing")
    # The local file was never created; assert the precondition the failure
    # depends on rather than assume it.
    assert not (workdir / _TOOL_NAME).exists(), "the local target must be absent"

    with pytest.raises(FileNotFoundError):
        _bind_and_run(program, catalogue, pathdir=pathdir, cwd=None)

    assert not sentinel.exists(), (
        "the PATH executable must never start when an explicit target is missing"
    )


@_requires_posix
def test_a_non_executable_explicit_target_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present but non-executable local file fails; the decoy never runs.

    A file without an execute bit is not a usable executable. The failure must
    come from the launch rather than from a fallback lookup that finds the
    ``PATH`` decoy.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    sentinel = tmp_path / "path-decoy-ran"
    _write_executable(
        workdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
        mode=0o644,
    )
    _write_executable(
        pathdir / _TOOL_NAME,
        _SENTINEL_SCRIPT.format(
            interpreter=sys.executable,
            sentinel=str(sentinel),
            marker=_PATH_MARKER,
        ),
    )
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="substitution-not-executable")

    with pytest.raises(PermissionError):
        _bind_and_run(program, catalogue, pathdir=pathdir, cwd=None)

    assert not sentinel.exists(), (
        "a non-executable explicit target must not fall back to the PATH decoy"
    )


@_requires_posix
def test_a_directory_explicit_target_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A directory in the local file's place fails; the decoy never runs."""
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    sentinel = tmp_path / "path-decoy-ran"
    (workdir / _TOOL_NAME).mkdir()
    _write_executable(
        pathdir / _TOOL_NAME,
        _SENTINEL_SCRIPT.format(
            interpreter=sys.executable,
            sentinel=str(sentinel),
            marker=_PATH_MARKER,
        ),
    )
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="substitution-directory")

    with pytest.raises(PermissionError):
        _bind_and_run(program, catalogue, pathdir=pathdir, cwd=None)

    assert not sentinel.exists(), (
        "a directory explicit target must not fall back to the PATH decoy"
    )


@_requires_posix
def test_a_bare_name_still_performs_an_intentional_path_lookup(
    tmp_path: Path,
) -> None:
    """The fix preserves intentional bare-name lookup, not just explicit paths.

    The counterpart to the substitution tests: binding ``"toolprobe"`` — no
    separator — is a deliberate ``PATH`` lookup and must still find the decoy.
    Without this, a regression that rejected every relative binding would pass
    the substitution tests while breaking the documented bare-name contract.
    """
    _, pathdir = _local_env(tmp_path)
    _write_executable(
        pathdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="bare-name-lookup")
    command = sh.make(program, catalogue=catalogue)()
    context = ExecutionContext(
        env={"PATH": str(pathdir)},
        env_mode=EnvMode.OVERLAY,
    )
    with (
        scoped(ScopeConfig(allowlist=frozenset([program]))),
        bind_executable(program, _TOOL_NAME, allow_relative=True),
    ):
        result = command.run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=context,
        )

    assert (result.stdout or "").startswith(f"{_PATH_MARKER}:"), (
        f"a bare name must still be looked up on PATH, got {result.stdout!r}"
    )


@_requires_posix
def test_the_execution_boundary_shares_the_same_namespace_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolver's explicitly relative result keeps its directory semantics.

    Lazy resolvers have a separate, trusted verbatim contract: Cuprum does not
    re-anchor or inspect their result. A resolver returning ``"./toolprobe"``
    must therefore still select the local file, because the verbatim string is
    itself path-shaped and the child resolves it against its inherited
    directory. This pins that the shared machinery does not strip the marker.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    local = _write_executable(
        workdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
    )
    _write_executable(
        pathdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="resolver-namespace")
    command = sh.make(program, catalogue=catalogue)()
    context = ExecutionContext(
        env={"PATH": str(pathdir)},
        env_mode=EnvMode.OVERLAY,
    )

    def resolver() -> str:
        """Return the explicit relative spelling the caller chose."""
        return f"./{_TOOL_NAME}"

    with (
        scoped(ScopeConfig(allowlist=frozenset([program]))),
        bind_executable(program, resolver),
    ):
        result = command.run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=context,
        )

    assert result.stdout == f"{_LOCAL_MARKER}:./{_TOOL_NAME}\n", (
        f"a resolver's explicit path must keep its directory semantics, got "
        f"{result.stdout!r}"
    )
    assert result.stdout.startswith(_LOCAL_MARKER), (
        f"the local file must run, not the PATH one, got {result.stdout!r}"
    )
    assert result.resolved_path == f"./{_TOOL_NAME}", (
        f"the resolver's result is used verbatim, got {result.resolved_path!r}"
    )
    assert local.exists(), "the local target must remain the file that ran"


@_requires_posix
def test_a_binding_registered_before_the_target_runs_once_it_appears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Construction is syntactic, so a binding may precede the file it names.

    The binding is registered while ``./toolprobe`` is absent, then the file is
    created and the same binding executes. This pins that the fix did not turn
    construction into a filesystem probe: a binding is valid to create before
    the target exists, and the launch fails only if it is still absent when a
    command runs.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="substitution-created-later")
    local = workdir / _TOOL_NAME
    assert not local.exists(), "the target must be absent at registration time"

    with (
        scoped(ScopeConfig(allowlist=frozenset([program]))),
        bind_executable(program, f"./{_TOOL_NAME}", allow_relative=True),
    ):
        # Registration succeeded with no file present; now create it.
        _write_executable(
            local,
            _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
        )
        _write_executable(
            pathdir / _TOOL_NAME,
            _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
        )
        result = sh.make(program, catalogue=catalogue)().run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=ExecutionContext(
                env={"PATH": str(pathdir)},
                env_mode=EnvMode.OVERLAY,
            ),
        )

    assert result.stdout == f"{_LOCAL_MARKER}:./{_TOOL_NAME}\n", (
        f"the file created after registration must run, got {result.stdout!r}"
    )


@_requires_posix
def test_a_command_built_before_the_scope_binds_when_it_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selection happens at execution, so a pre-built command still binds.

    The command is constructed outside any scope and only executed inside the
    binding's scope. A run that resolved at construction would use the
    catalogued name — the ``PATH`` decoy here — so only the local marker proves
    the binding applied at spawn.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    program = Program(_TOOL_NAME)
    catalogue = _catalogue(program, name="substitution-built-earlier")
    command = sh.make(program, catalogue=catalogue)()
    _write_executable(
        workdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
    )
    _write_executable(
        pathdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    context = ExecutionContext(
        env={"PATH": str(pathdir)},
        env_mode=EnvMode.OVERLAY,
    )

    with (
        scoped(ScopeConfig(allowlist=frozenset([program]))),
        bind_executable(program, f"./{_TOOL_NAME}", allow_relative=True),
    ):
        result = command.run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=context,
        )

    assert result.stdout == f"{_LOCAL_MARKER}:./{_TOOL_NAME}\n", (
        f"a command built before the scope must bind at execution, got "
        f"{result.stdout!r}"
    )
