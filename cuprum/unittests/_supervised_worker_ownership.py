"""Own fallback handles of Linux process-tree fixtures for their test scope."""

from __future__ import annotations

import contextlib
import sys
import typing as typ

from tests.helpers.worker_owner import WorkerOwner

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

_OWNERS: dict[Path, WorkerOwner] = {}


@contextlib.contextmanager
def retain_worker(pid_file: Path) -> cabc.Iterator[None]:
    """Publish a cleanup listener before one Linux fixture worker can start."""
    if not sys.platform.startswith("linux"):
        yield
        return
    if pid_file in _OWNERS:
        msg = "the fixture worker already has a cleanup owner"
        raise RuntimeError(msg)
    owner = WorkerOwner()
    discovery = pid_file.with_name(pid_file.name + ".owner")
    active: BaseException | None = None
    try:
        discovery.write_text(owner.address, encoding="utf-8")
        _OWNERS[pid_file] = owner
        yield
    except BaseException as error:
        active = error
        raise
    finally:
        _finish_owner(owner, pid_file, active)


def _finish_owner(
    owner: WorkerOwner,
    pid_file: Path,
    active: BaseException | None,
) -> None:
    """Retire the known worker and all discovery resources without hiding failure."""
    actions: tuple[cabc.Callable[[], object], ...] = (owner.close,)
    if _OWNERS.get(pid_file) is owner:
        _OWNERS.pop(pid_file)
        discovery = pid_file.with_name(pid_file.name + ".owner")
        actions = (
            lambda: owner.stop(
                None, context="fixture ownership teardown", required=False
            ),
            owner.close,
            lambda: discovery.unlink(missing_ok=True),
        )
    primary = active
    for action in actions:
        try:
            action()
        except Exception as error:  # ruff: ignore[blind-except] - every owned resource must be released beside a primary failure.
            primary = _record_cleanup_error(primary, error)
    if active is None and primary is not None:
        raise primary


def _record_cleanup_error(
    primary: BaseException | None, error: BaseException
) -> BaseException:
    """Keep the first failure and attach any later ownership cleanup error."""
    if primary is None:
        return error
    primary.add_note(f"fixture ownership cleanup failed: {error}")
    return primary


def _read_recorded_pid(pid_file: Path, *, context: str) -> int | None:
    """Read marker text, returning None only when its path is absent."""
    try:
        contents = pid_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return _parse_recorded_pid(contents, pid_file=pid_file, context=context)


def _parse_recorded_pid(contents: str, *, pid_file: Path, context: str) -> int:
    """Validate marker text without performing any filesystem operation."""
    stripped = contents.strip()
    if not stripped:
        msg = f"{context}: pid file {pid_file} is empty"
        raise RuntimeError(msg)
    try:
        pid = int(stripped)
    except ValueError as error:
        msg = f"{context}: pid file {pid_file} is malformed: {stripped!r}"
        raise RuntimeError(msg) from error
    if pid <= 0:
        msg = f"{context}: pid file {pid_file} names invalid pid {pid}"
        raise RuntimeError(msg)
    return pid


def _owner_for(pid_file: Path) -> WorkerOwner | None:
    """Return the capability owner registered for this fixture lifetime."""
    return _OWNERS.get(pid_file)


def kill_recorded_worker(pid_file: Path, *, context: str) -> int | None:
    """Stop a worker through the capability retained before PID publication.

    Parameters
    ----------
    pid_file : pathlib.Path
        Readiness marker belonging to the active fallback ownership scope.
    context : str
        Case description used in cleanup diagnostics.

    Returns
    -------
    int | None
        The readiness PID, or ``None`` if readiness was never published.

    Raises
    ------
    RuntimeError
        If the PID marker or retained capability is missing or malformed, the
        capability belongs to a different worker, or cleanup cannot complete.
    OSError
        If the readiness marker cannot be read.
    """  # ruff: ignore[docstring-extraneous-exception] - marker reads and retained owner operations propagate their errors.
    pid = _read_recorded_pid(pid_file, context=context)
    owner = _owner_for(pid_file)
    if owner is None:
        if pid is None:
            return None
        msg = f"{context}: the fixture worker has no retained cleanup handle"
        raise RuntimeError(msg)
    owner.stop(pid, context=context, required=pid is not None)
    return pid


def os_kill_and_wait(pid_file: Path, *, context: str) -> None:
    """Retire the known worker without acquiring any identity from its PID."""
    kill_recorded_worker(pid_file, context=context)
