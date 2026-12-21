"""Shared process probes and fixtures for the supervised contract scripts.

The readiness tests run the embedded child fixtures directly and need to read
their fixture source, start them with a controlled environment, observe their
worker processes, and release any worker even when an assertion fails. Keeping
those probe helpers here leaves the test module focused on the contracts it
specifies.
"""

from __future__ import annotations

import ast
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the fixtures and probes are fixed argv with no shell expansion.
import typing as typ
from pathlib import Path

from tests.helpers.worker_owner import WorkerOwner

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = Path(__file__).resolve().parents[2]
_WORKER_OWNERS: dict[Path, WorkerOwner] = {}


def _assignment_names(node: ast.Assign) -> list[str | None]:
    """Return the simple names an assignment binds, if any."""
    return [
        target.id if isinstance(target, ast.Name) else None for target in node.targets
    ]


def embedded_child_script(filename: str) -> str:
    """Return the literal child fixture from a script or its sibling module.

    Parameters
    ----------
    filename:
        Script below ``scripts/`` whose module-level ``_CHILD`` string is
        needed by a contract test.

    Returns
    -------
    str
        The literal child script source.

    Raises
    ------
    AssertionError
        If the script has no ``_CHILD`` assignment.
    TypeError
        If ``_CHILD`` is not a string literal.
    OSError
        If the script source cannot be read.
    SyntaxError
        If the script source is invalid Python.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated literal validation and source reading propagate these errors.
    script_path = ROOT / "scripts" / filename
    tree = ast.parse(script_path.read_text(encoding="utf-8"))
    assignment = _find_assignment(tree, "_CHILD")
    if assignment is None and (imported := _child_import(tree)) is not None:
        module_path, name = imported
        module_tree = ast.parse(module_path.read_text(encoding="utf-8"))
        assignment = _find_assignment(module_tree, name)
    if assignment is not None:
        return _literal_child(assignment.value)
    msg = f"{filename} must define a _CHILD fixture"
    raise AssertionError(msg)


def _find_assignment(tree: ast.Module, name: str) -> ast.Assign | None:
    """Find one module-level assignment to *name*."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and name in _assignment_names(node):
            return node
    return None


def _child_import(tree: ast.Module) -> tuple[Path, str] | None:
    """Resolve the sibling module that supplies an imported ``_CHILD``."""
    imported = next(
        (
            (node, alias)
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module is not None
            for alias in node.names
            if _is_child_alias(alias)
        ),
        None,
    )
    if imported is None:
        return None
    node, alias = imported
    module = node.module
    if module is None:
        return None
    path = ROOT / "scripts" / f"{module.replace('.', '/')}.py"
    return path, alias.name


def _is_child_alias(alias: ast.alias) -> bool:
    """Report whether *alias* exposes the fixture as ``_CHILD``."""
    return alias.name == "_CHILD" or alias.asname == "_CHILD"


def _literal_child(node: ast.expr) -> str:
    """Evaluate one literal child fixture assignment."""
    value = ast.literal_eval(node)
    if not isinstance(value, str):
        msg = "the child fixture must be a string"
        raise TypeError(msg)
    return value


def is_running(pid: int) -> bool:
    """Report whether a process is live and not a zombie.

    Parameters
    ----------
    pid:
        Process identifier to inspect.

    Returns
    -------
    bool
        Whether the process is live and not a zombie. An inaccessible proc
        entry is treated as live because its state cannot be disproved.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    state = stat.rsplit(")", 1)[-1].split()[0]
    return state != "Z"


def release_pid_file(path: Path) -> None:
    """Stop a worker through the capability retained when its fixture started.

    Parameters
    ----------
    path:
        Marker written by the fixture worker, or a registered alias for that
        worker. The number in the file is checked against the retained owner;
        it is never used to acquire or signal a process.

    Raises
    ------
    AssertionError
        If the marker exists without a retained owner or contains an invalid
        readiness PID.
    RuntimeError
        If the readiness PID differs from the retained worker or its guardian
        does not confirm cleanup.
    TimeoutError
        If the retained worker cannot be stopped within the guardian deadline.
    OSError
        If a socket or descriptor operation fails during cleanup.
    """  # ruff: ignore[docstring-extraneous-exception] - these errors propagate from WorkerOwner.stop.
    key = path.resolve()
    owner = _WORKER_OWNERS.get(key)
    if owner is None:
        if key.exists():
            msg = f"{path}: no retained owner exists for this worker marker"
            raise AssertionError(msg)
        return
    try:
        expected_pid = _read_fixture_pid(key)
        owner.stop(
            expected_pid,
            context=f"fixture worker from {path}",
            required=expected_pid is not None,
        )
    except BaseException:
        _forget_worker_owner(owner)
        raise
    _WORKER_OWNERS.pop(key, None)
    if not any(candidate is owner for candidate in _WORKER_OWNERS.values()):
        owner.close()


def _read_fixture_pid(path: Path) -> int | None:
    """Read an optional readiness PID without treating it as authority."""
    try:
        contents = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    try:
        pid = int(contents)
    except ValueError as error:
        msg = f"{path}: fixture worker marker is not a process ID"
        raise AssertionError(msg) from error
    if pid <= 0:
        msg = f"{path}: fixture worker marker has invalid PID {pid}"
        raise AssertionError(msg)
    return pid


def _forget_worker_owner(owner: WorkerOwner) -> None:
    """Close one failed owner and remove all of its marker aliases."""
    for path, candidate in list(_WORKER_OWNERS.items()):
        if candidate is owner:
            del _WORKER_OWNERS[path]
    owner.close()


def wait_for_exit(
    process: subprocess.Popen[str],
    *,
    timeout: float,
) -> None:
    """Wait for a fixture process and kill it if the deadline expires.

    Parameters
    ----------
    process:
        Process started by the caller. The caller retains ownership and must
        arrange cleanup if this helper returns successfully.
    timeout:
        Maximum time to wait for the process.

    Raises
    ------
    AssertionError
        If the process exceeds the deadline.
    """
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)
        msg = f"fixture did not exit within {timeout}s"
        raise AssertionError(msg) from None


def collect_output(
    process: subprocess.Popen[str],
) -> tuple[int, str, str]:
    """Collect a fixture process's output within a bounded wait.

    Parameters
    ----------
    process:
        Process started by the caller. The caller owns the process and its
        final cleanup.

    Returns
    -------
    tuple[int, str, str]
        Exit status, standard output, and standard error.

    Raises
    ------
    AssertionError
        If the first collection times out but cleanup succeeds, or the
        process has no recorded status.
    subprocess.TimeoutExpired
        If the cleanup retry expires before the fixture exits or its output
        pipes close. A worker can inherit those pipes and keep them open
        after the fixture exits.
    """  # ruff: ignore[docstring-extraneous-exception] - the retry's communicate call may propagate TimeoutExpired.
    try:
        stdout, stderr = process.communicate(timeout=5.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5.0)
        msg = "a worker still held the fixture's output pipes"
        raise AssertionError(msg) from None
    if process.returncode is None:
        msg = "an exited fixture owes a status"
        raise AssertionError(msg)
    return process.returncode, stdout, stderr


def start_fixture(
    argv: cabc.Sequence[str],
    env: dict[str, str],
) -> subprocess.Popen[str]:
    """Start a fixture with captured text streams.

    Parameters
    ----------
    argv:
        Argument vector for the fixed fixture command.
    env:
        Complete child environment.

    Returns
    -------
    subprocess.Popen[str]
        The running process. The caller owns it and must collect or terminate
        it.

    Raises
    ------
    OSError
        If the fixture process cannot be started.
    RuntimeError
        If one of its marker paths is already registered to another fixture.
    """
    owner = WorkerOwner()
    child_environment = dict(env)
    child_environment["CUPRUM_TEST_WORKER_OWNER"] = owner.address
    owner_paths = [Path(env["WORKER_MARKER"]).resolve()]
    if fake_marker := env.get("FAKE_SETSID_PID"):
        owner_paths.append(Path(fake_marker).resolve())
    collision = next((path for path in owner_paths if path in _WORKER_OWNERS), None)
    if collision is not None:
        owner.close()
        msg = f"a fixture worker owner is already registered for {collision}"
        raise RuntimeError(msg)
    for path in owner_paths:
        _WORKER_OWNERS[path] = owner
    try:
        return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
            list(argv),
            env=child_environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError:
        _forget_worker_owner(owner)
        raise


def child_env(marker: Path, report: Path, **extra: str) -> dict[str, str]:
    """Build the environment for one isolated child fixture case.

    Parameters
    ----------
    marker:
        Path where the worker records readiness.
    report:
        Path where the fixture writes its output report.
    **extra:
        Additional string environment values that override defaults.

    Returns
    -------
    dict[str, str]
        A copy of the current environment with fixture paths and settings.
    """
    env = dict(os.environ)
    env.update({
        "WORKER_MARKER": str(marker),
        "GC_COVERAGE_OUTPUT": str(report),
        "WRITE_REPORT": "0",
        **extra,
    })
    return env


def fake_setsid_stub(directory: Path, body: str) -> Path:
    """Write an executable ``setsid`` test stub.

    Parameters
    ----------
    directory:
        Directory that will contain the executable stub.
    body:
        Shell statements placed after the stub's interpreter line.

    Returns
    -------
    pathlib.Path
        Path to the executable stub.

    """
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / "setsid"
    stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    stub.chmod(0o755)
    return stub
