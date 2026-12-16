"""Every public execution route selects the same explicit-path executable.

The defect lived upstream of the spawn, in the resolution that all routes share,
so fixing one route and not the others would be surprising rather than
expected. These cases still exercise each route independently: a route that
resolved the binding itself, or that bypassed ``_bound_executable``, would show
up as one route running the ``PATH`` decoy while the others ran the local file.

Routes covered: ``run()`` / ``run_sync()``, ``run_bytes()`` /
``run_bytes_sync()``, ``lines()``, ``start()``, ``start_bytes()``, a detached
launch, and both stages of a pipeline. Each runs a real child that prints the
marker and the path it was started as, so the assertion reads what actually
ran. The controlled ``PATH`` holds a same-named decoy that would win under the
defect.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import os
import sys
import time
import typing as typ

import pytest

from cuprum import ScopeConfig, scoped, sh
from cuprum.catalogue import ProgramCatalogue
from cuprum.context.env_overlay import EnvMode
from cuprum.context.registration import bind_executable
from cuprum.program import Program
from cuprum.sh import ExecutionContext, RunOutputOptions

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum.sh import BytesCommandResult, CommandResult, SafeCmd

_TOOL_NAME = "routeprobe"
_LOCAL_MARKER = "LOCAL-ROUTE"
_PATH_MARKER = "PATH-ROUTE"

_SCRIPT = (
    "#!{interpreter}\nimport sys\nsys.stdout.write('{marker}:' + sys.argv[0] + '\\n')\n"
)
_RELAY_SCRIPT = (
    "#!{interpreter}\n"
    "import sys\n"
    "relayed = sys.stdin.read()\n"
    "sys.stdout.write(relayed)\n"
    "sys.stdout.write('{marker}:' + sys.argv[0] + '\\n')\n"
)

_requires_posix = pytest.mark.skipif(
    os.name != "posix",
    reason="the route witnesses plant POSIX shell scripts",
)


def _local_env(tmp_path: Path) -> tuple[Path, Path]:
    """Create and populate the controlled working and ``PATH`` directories."""
    workdir = tmp_path / "work"
    pathdir = tmp_path / "pathbin"
    workdir.mkdir()
    pathdir.mkdir()
    _write(
        workdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
    )
    _write(
        pathdir / _TOOL_NAME,
        _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    return workdir, pathdir


def _write(path: Path, body: str) -> Path:
    """Write an executable script at *path*.

    Returns
    -------
    Path
        The path that was written, for callers that need it in an assertion.
    """
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _wait_for(path: Path, *, attempts: int = 400, delay: float = 0.01) -> bool:
    """Poll *path* for existence, up to a bounded number of attempts.

    Returns
    -------
    bool
        ``True`` once the path exists, or ``False`` when the attempts run out.
    """
    for _ in range(attempts):
        if path.exists():
            return True
        time.sleep(delay)
    return path.exists()


@dc.dataclass(frozen=True, slots=True)
class _RouteScope:
    """The bound command and environment a route witness runs under."""

    command: SafeCmd
    context: ExecutionContext
    expected: str = _LOCAL_MARKER
    path_marker: str = _PATH_MARKER


def _context(pathdir: Path) -> ExecutionContext:
    """Build an execution context with the controlled ``PATH`` and no ``cwd``.

    No ``cwd`` is supplied deliberately: the child then inherits the process
    directory, which the fixture has changed into the directory holding the
    local file. That is the original defect's shape — an explicit relative path
    with no execution directory — and is what a supplied directory would
    otherwise shade.

    Returns
    -------
    ExecutionContext
        The execution context carrying the controlled ``PATH``.
    """
    return ExecutionContext(env={"PATH": str(pathdir)}, env_mode=EnvMode.OVERLAY)


def _make_command(program: Program, catalogue: ProgramCatalogue) -> SafeCmd:
    """Build the bound command for *program* from *catalogue*."""
    return sh.make(program, catalogue=catalogue)()


def _assert_text_route(
    result: CommandResult,
    scope: _RouteScope,
    route: str,
) -> None:
    """Assert a text-result route ran the local file, not the ``PATH`` decoy."""
    assert (result.stdout or "").startswith(f"{scope.expected}:"), (
        f"{route} must run the local file, got {result.stdout!r}"
    )
    assert scope.path_marker not in (result.stdout or ""), (
        f"{route} must not run the PATH file, got {result.stdout!r}"
    )


def _assert_bytes_route(
    result: BytesCommandResult,
    scope: _RouteScope,
    route: str,
) -> None:
    """Assert a byte-result route ran the local file, not the ``PATH`` decoy."""
    stdout = result.stdout or b""
    assert stdout.startswith(scope.expected.encode()), (
        f"{route} must run the local file, got {result.stdout!r}"
    )
    assert scope.path_marker.encode() not in stdout, (
        f"{route} must not run the PATH file, got {result.stdout!r}"
    )


@pytest.fixture
def route_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> cabc.Iterator[_RouteScope]:
    """Enter a binding scope whose local file is ``./routeprobe``.

    Yields
    ------
    _RouteScope
        The bound command and execution context the route witnesses run under.
    """
    workdir, pathdir = _local_env(tmp_path)
    monkeypatch.chdir(workdir)
    program = Program(_TOOL_NAME)
    catalogue = ProgramCatalogue.from_programs(program, name="route-witness")
    with contextlib.ExitStack() as stack:
        stack.enter_context(scoped(ScopeConfig(allowlist=frozenset([program]))))
        stack.enter_context(
            bind_executable(program, f"./{_TOOL_NAME}", allow_relative=True)
        )
        yield _RouteScope(
            command=_make_command(program, catalogue),
            context=_context(pathdir),
        )


@_requires_posix
def test_run_sync_selects_the_local_file(route_scope: _RouteScope) -> None:
    """The blocking capture route runs the local, not the ``PATH``, file."""
    result = route_scope.command.run_sync(
        output=RunOutputOptions(capture=True, echo=False),
        context=route_scope.context,
    )
    _assert_text_route(result, route_scope, "run_sync")


@_requires_posix
def test_run_bytes_sync_selects_the_local_file(route_scope: _RouteScope) -> None:
    """The byte-result route runs the local file too."""
    result = route_scope.command.run_bytes_sync(context=route_scope.context)
    _assert_bytes_route(result, route_scope, "run_bytes_sync")


@_requires_posix
def test_start_selects_the_local_file(route_scope: _RouteScope) -> None:
    """The handle route runs the local file."""

    async def orchestrate() -> CommandResult:
        """Start the command and await its outcome."""
        handle = await route_scope.command.start(
            output=RunOutputOptions(capture=True),
            context=route_scope.context,
        )
        return await handle.wait()

    result = asyncio.run(orchestrate())
    _assert_text_route(result, route_scope, "start")


@_requires_posix
def test_start_bytes_selects_the_local_file(route_scope: _RouteScope) -> None:
    """The byte-handle route runs the local file."""

    async def orchestrate() -> BytesCommandResult:
        """Start the command in byte mode and await its outcome."""
        handle = await route_scope.command.start_bytes(context=route_scope.context)
        return await handle.wait()

    result = asyncio.run(orchestrate())
    _assert_bytes_route(result, route_scope, "start_bytes")


@_requires_posix
def test_lines_selects_the_local_file(route_scope: _RouteScope) -> None:
    """The line-iteration route runs the local file."""

    async def collect() -> list[str]:
        """Iterate the streamed lines and return their text."""
        async with route_scope.command.lines(
            output=RunOutputOptions(capture=True, echo=False),
            context=route_scope.context,
        ) as stream:
            return [event.text async for event in stream]

    lines = asyncio.run(collect())
    assert lines, "line iteration must yield the child's line"
    assert lines[0].startswith(f"{route_scope.expected}:"), (
        f"lines must run the local file, got {lines!r}"
    )


@_requires_posix
def test_a_detached_launch_selects_the_local_file(
    route_scope: _RouteScope,
    tmp_path: Path,
) -> None:
    """A detached launch resolves the same local file a managed run would.

    The child writes its marker to a file, because a detached launch connects
    the standard streams to ``/dev/null``. The receipt's ``executable`` is
    asserted too: it must name the local file, not the bare name.
    """
    marker_file = tmp_path / "detached-marker"
    write_marker = (
        f"pathlib.Path({str(marker_file)!r})"
        ".write_text(sys.argv[0], encoding='utf-8')\n"
    )
    body = f"#!{sys.executable}\nimport pathlib, sys\n{write_marker}"
    # Re-point the local file at a marker-writing variant while keeping the
    # binding and working directory the same.
    (tmp_path / "work" / _TOOL_NAME).write_text(body, encoding="utf-8")
    receipt = route_scope.command.launch_detached_sync(context=route_scope.context)
    assert receipt.executable.endswith(_TOOL_NAME), (
        f"the receipt must name the local file, got {receipt.executable!r}"
    )
    assert _wait_for(marker_file), "the detached child must have run"
    assert not receipt.executable.endswith(_PATH_MARKER), "the PATH file must not run"


@_requires_posix
def test_both_pipeline_stages_select_their_local_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each pipeline stage runs the file in the effective directory."""
    workdir = tmp_path / "work"
    pathdir = tmp_path / "pathbin"
    workdir.mkdir()
    pathdir.mkdir()
    # No execution directory is supplied below, so the stages inherit the
    # process directory; change into the one the explicit relative paths name.
    monkeypatch.chdir(workdir)
    _write(
        workdir / "producer.py",
        _SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
    )
    _write(
        workdir / "consumer.py",
        _RELAY_SCRIPT.format(interpreter=sys.executable, marker=_LOCAL_MARKER),
    )
    # Same-named decoys on the controlled PATH: under the defect (``"./"``
    # normalized to a bare name) a stage would run one of these instead.
    _write(
        pathdir / "producer.py",
        _SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    _write(
        pathdir / "consumer.py",
        _RELAY_SCRIPT.format(interpreter=sys.executable, marker=_PATH_MARKER),
    )
    producer_prog = Program("route-producer")
    consumer_prog = Program("route-consumer")
    catalogue = ProgramCatalogue.from_programs(
        producer_prog,
        consumer_prog,
        name="route-pipeline",
    )
    pipeline = (
        sh.make(producer_prog, catalogue=catalogue)()
        | sh.make(consumer_prog, catalogue=catalogue)()
    )
    with (
        scoped(ScopeConfig(allowlist=frozenset([producer_prog, consumer_prog]))),
        bind_executable(producer_prog, "./producer.py", allow_relative=True),
        bind_executable(consumer_prog, "./consumer.py", allow_relative=True),
    ):
        result = pipeline.run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=_context(pathdir),
        )
    assert result.stdout == (
        f"{_LOCAL_MARKER}:./producer.py\n{_LOCAL_MARKER}:./consumer.py\n"
    ), f"both stages must run their local files, got {result.stdout!r}"
    assert _PATH_MARKER not in result.stdout, (
        f"no stage may run a PATH decoy, got {result.stdout!r}"
    )
