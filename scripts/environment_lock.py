"""Serialize worktree project-environment access across concurrent gates.

Cuprum keeps one persistent uv project environment at ``.venv`` in each
worktree. Several Make leaves can mutate that environment (``uv venv --clear``,
``uv sync``, ``uv run``, ``maturin develop``) while other leaves consume it
(``uv run pytest``, ``ty check --python .venv``, interpreter probes). Two
independent gate processes that reach the same worktree at once can therefore
delete or replace the environment under a running consumer.

This launcher is the single supported entrypoint for such operations. It takes
one advisory exclusive lock per canonicalised worktree at
``.cache/cuprum-environment.lock``, validates that the command has not been
redirected to another environment, and then runs the command with the lock held
for the command and every descendant that inherits the descriptor. A
descendant that targets the same lock path runs without reacquiring, so nested
Make and uv calls cannot deadlock. The lock file is created if absent and never
unlinked; the kernel releases the lock when the owning descriptor closes.

The module deliberately imports only the Python standard library. It runs
before the environment it protects is acquired, so importing ``cuprum``,
``scripts``, ``tests``, or any third-party package would make the guard depend
on the very environment whose mutation it is preventing. This is the narrow
bootstrap exception to the repository's usual dependency-injection rules: the
ambient environment is this process-boundary adapter's input, and tests inject
it through :func:`run` rather than reading it globally.

Usage::

    python3 scripts/environment_lock.py --worktree /path/to/worktree -- \
        uv run pytest

Exit status is the guarded command's own status. A lock that cannot be
acquired within the bound exits with :data:`LOCK_TIMEOUT_EXIT` before the
command starts. A rejected environment redirection exits with
:data:`CONFIGURATION_EXIT` before acquisition.
"""

from __future__ import annotations

import argparse
import dataclasses as dc
import importlib
import os
import pathlib as pth
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = (
    "CONFIGURATION_EXIT",
    "DEFAULT_TIMEOUT_SECONDS",
    "LOCK_TIMEOUT_EXIT",
    "MARKER_ENV",
    "ConfigurationError",
    "LockRequest",
    "LockTimeoutError",
    "acquire_lock",
    "canonical_worktree",
    "lock_path_for",
    "main",
    "run",
)

#: Names the worktree environment lock in the guarded child environment.
MARKER_ENV = "CUPRUM_ENVIRONMENT_LOCK_HELD"

#: Exit status for a contender that could not acquire the lock in time.
LOCK_TIMEOUT_EXIT = 75

#: Exit status for a command that would redirect uv outside the locked tree.
CONFIGURATION_EXIT = 78

#: How long a contender waits for the lock by default, in seconds.
DEFAULT_TIMEOUT_SECONDS = 3600.0

#: The lock location, relative to the worktree root. ``.cache`` is ignored by
#: Git and survives ``make clean``.
LOCK_RELATIVE = pth.Path(".cache") / "cuprum-environment.lock"

#: Interval between lock attempts, in seconds.
_POLL_SECONDS = 0.1

#: uv options that select a project or working directory other than the
#: guarded worktree.
_REDIRECTING_OPTIONS = ("--project", "--directory")

#: uv environment variables that select a project or working directory.
_REDIRECTING_ENVIRONMENT = ("UV_PROJECT", "UV_WORKING_DIR")

#: Environment variable that redirects the project environment.
_ENVIRONMENT_REDIRECT = "UV_PROJECT_ENVIRONMENT"

#: Values that do not enable a presence-based uv switch.
_INACTIVE_VALUES = frozenset({"", "0", "false", "no", "off"})


class LockTimeoutError(RuntimeError):
    """The worktree environment lock was not acquired within the bound."""


class ConfigurationError(RuntimeError):
    """The guarded command would escape the locked project environment."""


@dc.dataclass(frozen=True)
class LockRequest:
    """The canonical worktree and the lock that protects its environment.

    Attributes
    ----------
    worktree : pathlib.Path
        Canonicalised worktree root containing ``pyproject.toml``.
    lock_path : pathlib.Path
        Canonicalised lock file path for that worktree.
    """

    worktree: pth.Path
    lock_path: pth.Path


def _is_active(value: str | None) -> bool:
    """Return whether a presence-based uv switch is enabled."""
    return value is not None and value.strip().lower() not in _INACTIVE_VALUES


def canonical_worktree(explicit: pth.Path | None) -> pth.Path:
    """Return the canonical worktree root, refusing a directory without one.

    Parameters
    ----------
    explicit : pathlib.Path or None
        Root supplied by the caller, or ``None`` to derive it from this script.

    Returns
    -------
    pathlib.Path
        The resolved worktree root.

    Raises
    ------
    ConfigurationError
        If the path is not a directory or does not contain ``pyproject.toml``.
    """
    candidate = explicit or pth.Path(__file__).resolve().parent.parent
    root = pth.Path(candidate).expanduser().resolve()
    if not root.is_dir():
        message = f"guarded worktree is not a directory: {root}"
        raise ConfigurationError(message)
    if not (root / "pyproject.toml").is_file():
        message = f"guarded worktree has no pyproject.toml: {root}"
        raise ConfigurationError(message)
    return root


def lock_path_for(worktree: pth.Path, override: pth.Path | None) -> pth.Path:
    """Return the canonical lock path for a worktree or an explicit override.

    Parameters
    ----------
    worktree : pathlib.Path
        Canonical worktree root.
    override : pathlib.Path or None
        Explicit lock file supplied by a test or an operator.

    Returns
    -------
    pathlib.Path
        The resolved lock file path.
    """
    if override is not None:
        return pth.Path(override).expanduser().resolve()
    return (worktree / LOCK_RELATIVE).resolve()


def _protected_environment(worktree: pth.Path) -> pth.Path:
    """Return the project environment path the lock protects."""
    return (worktree / ".venv").resolve()


def _resolve_within(value: str, worktree: pth.Path) -> pth.Path:
    """Resolve a caller-supplied path relative to the worktree."""
    candidate = pth.Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = worktree / candidate
    return candidate.resolve()


def _identity(path: pth.Path) -> str:
    """Return the comparison identity for a canonical path."""
    return os.path.normcase(str(path))


def _uv_program(command: cabc.Sequence[str]) -> bool:
    """Return whether the guarded program is uv."""
    if not command:
        return False
    name = pth.Path(command[0]).name.lower()
    return name in {"uv", "uv.exe"}


def _require_same(
    *,
    label: str,
    actual: pth.Path,
    expected: pth.Path,
) -> None:
    """Require two canonical paths to name the same object, ignoring case."""
    if _identity(actual) != _identity(expected):
        message = (
            f"{label} redirects the guarded command to {actual}, but this "
            f"worktree owns {expected}; run the command outside the guard "
            "for a different environment"
        )
        raise ConfigurationError(message)


def _check_environment_redirection(
    environ: cabc.Mapping[str, str],
    worktree: pth.Path,
) -> None:
    """Reject uv environment variables that escape the guarded worktree."""
    protected = _protected_environment(worktree)
    redirected_environment = environ.get(_ENVIRONMENT_REDIRECT)
    if redirected_environment is not None:
        _require_same(
            label=_ENVIRONMENT_REDIRECT,
            actual=_resolve_within(redirected_environment, worktree),
            expected=protected,
        )
    for name in _REDIRECTING_ENVIRONMENT:
        value = environ.get(name)
        if value is not None:
            _require_same(
                label=name,
                actual=_resolve_within(value, worktree),
                expected=worktree,
            )


def _option_value(
    command: cabc.Sequence[str],
    option: str,
    index: int,
) -> tuple[str, int] | None:
    """Return one option's value and the index after it, if present."""
    argument = command[index]
    prefix = f"{option}="
    if argument.startswith(prefix):
        return argument[len(prefix) :], index + 1
    if argument == option and index + 1 < len(command):
        return command[index + 1], index + 2
    return None


def _check_argument_redirection(
    command: cabc.Sequence[str],
    worktree: pth.Path,
) -> None:
    """Reject uv argv that selects another project or working directory."""
    index = 1
    while index < len(command):
        argument = command[index]
        if argument == "--":
            return
        for option in _REDIRECTING_OPTIONS:
            found = _option_value(command, option, index)
            if found is None:
                continue
            value, index = found
            _require_same(
                label=option,
                actual=_resolve_within(value, worktree),
                expected=worktree,
            )
            break
        else:
            index += 1


def _check_active_environment(
    environ: cabc.Mapping[str, str],
    command: cabc.Sequence[str],
    worktree: pth.Path,
) -> None:
    """Reject ``--active``/``UV_ACTIVE`` with a foreign ``VIRTUAL_ENV``."""
    active = "--active" in command or _is_active(environ.get("UV_ACTIVE"))
    if not active:
        return
    virtual_environment = environ.get("VIRTUAL_ENV")
    if virtual_environment is None:
        return
    _require_same(
        label="VIRTUAL_ENV",
        actual=_resolve_within(virtual_environment, worktree),
        expected=_protected_environment(worktree),
    )


def require_shared_environment(
    command: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
    worktree: pth.Path,
) -> None:
    """Reject any redirection that would escape the locked worktree.

    Parameters
    ----------
    command : sequence of str
        The guarded argv, whose first element is the program.
    environ : collections.abc.Mapping of str to str
        The environment the guarded command would inherit.
    worktree : pathlib.Path
        The canonical worktree root the lock protects.

    Raises
    ------
    ConfigurationError
        If uv would use a project, working directory, active environment, or
        project environment other than the guarded worktree's.
    """  # ruff: ignore[docstring-extraneous-exception] - the refusal propagates from helpers.
    if not _uv_program(command):
        return
    _check_environment_redirection(environ, worktree)
    _check_argument_redirection(command, worktree)
    _check_active_environment(environ, command, worktree)


def _marker_matches(environ: cabc.Mapping[str, str], request: LockRequest) -> bool:
    """Return whether this process already descends from the lock owner."""
    return environ.get(MARKER_ENV) == _identity(request.lock_path)


def _report_wait(lock_path: pth.Path, timeout: float) -> None:
    """Report one contention diagnostic, naming the waited-for lock."""
    print(
        f"[cuprum env-lock] waiting up to {timeout:g}s for {lock_path}; "
        "another gate owns this worktree's project environment",
        file=sys.stderr,
        flush=True,
    )


def _report_busy(lock_path: pth.Path) -> None:
    """Report a non-blocking acquisition that found the lock held."""
    print(
        f"[cuprum env-lock] busy: {lock_path} is owned by another gate",
        file=sys.stderr,
        flush=True,
    )


def _try_lock_posix(fd: int) -> bool:
    """Attempt an exclusive POSIX lock without blocking."""
    import fcntl  # POSIX-only; the Windows path never imports this.

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _try_lock_windows(fd: int, *, module: object | None = None) -> bool:
    """Attempt an exclusive Windows lock without blocking."""
    msvcrt = module if module is not None else importlib.import_module("msvcrt")
    locking = typ.cast("typ.Any", msvcrt).locking
    try:
        locking(fd, typ.cast("typ.Any", msvcrt).LK_NBLCK, 1)
    except OSError:
        return False
    return True


def _try_lock(fd: int) -> bool:
    """Attempt the platform's exclusive lock without blocking."""
    if os.name == "nt":
        return _try_lock_windows(fd)
    return _try_lock_posix(fd)


@dc.dataclass(frozen=True)
class WaitHooks:
    """The clock, sleep, and diagnostics an acquisition uses.

    Grouping them lets a test drive time and contention without sleeping or
    racing a real lock, while production supplies the defaults.

    Attributes
    ----------
    try_lock : collections.abc.Callable
        One non-blocking lock attempt.
    clock : collections.abc.Callable
        Monotonic clock.
    sleep : collections.abc.Callable
        Wait function.
    report : collections.abc.Callable
        One contention diagnostic.
    """

    try_lock: cabc.Callable[[int], bool] = _try_lock
    clock: cabc.Callable[[], float] = time.monotonic
    sleep: cabc.Callable[[float], None] = time.sleep
    report: cabc.Callable[[pth.Path, float], None] = _report_wait


#: The production seams, kept as one module-level value so the default argument
#: is not a function call evaluated at definition time.
_DEFAULT_WAIT_HOOKS = WaitHooks()


def acquire_lock(
    fd: int,
    *,
    lock_path: pth.Path,
    timeout: float,
    hooks: WaitHooks = _DEFAULT_WAIT_HOOKS,
) -> None:
    """Acquire the lock within ``timeout`` seconds, reporting one wait.

    Parameters
    ----------
    fd : int
        An open descriptor for the lock file.
    lock_path : pathlib.Path
        The lock file, used only for diagnostics.
    timeout : float
        Seconds to wait. Zero attempts once and then reports contention.
    hooks : WaitHooks, optional
        Clock, sleep, lock attempt, and diagnostic seams; production uses the
        defaults and tests inject fakes.

    Raises
    ------
    LockTimeoutError
        If the lock is still held when the bound expires.
    """
    if hooks.try_lock(fd):
        return
    if timeout <= 0:
        _report_busy(lock_path)
        raise LockTimeoutError
    hooks.report(lock_path, timeout)
    deadline = hooks.clock() + timeout
    while True:
        remaining = deadline - hooks.clock()
        if remaining <= 0:
            raise LockTimeoutError
        hooks.sleep(min(_POLL_SECONDS, remaining))
        if hooks.try_lock(fd):
            return


def _open_lock_file(lock_path: pth.Path) -> int:
    """Create the lock file and return a read-write descriptor."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)


def _supervise(command: cabc.Sequence[str], environ: cabc.Mapping[str, str]) -> int:
    """Run the command with the caller's standard streams and status."""
    argv = list(command)
    if os.name == "nt":
        return _spawn_and_wait(argv, environ)
    os.execvpe(  # ruff: ignore[start-process-with-no-shell] - fixed argv, no shell.
        argv[0],
        argv,
        dict(environ),
    )
    message = "os.execvpe returned unexpectedly"
    raise AssertionError(message)


def _spawn_and_wait(argv: cabc.Sequence[str], environ: cabc.Mapping[str, str]) -> int:
    """Run a child on platforms where the lock cannot cross ``exec``."""
    process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        list(argv),
        env=dict(environ),
    )
    try:
        return process.wait()
    except KeyboardInterrupt:
        process.terminate()
        process.wait()
        return 130


def _split_command(argv: cabc.Sequence[str]) -> tuple[list[str], list[str]]:
    """Split launcher options from the command at the first ``--``."""
    separator = list(argv).index("--") if "--" in argv else -1
    if separator < 0:
        message = "the guarded command must follow a -- separator"
        raise ConfigurationError(message)
    return list(argv[:separator]), list(argv[separator + 1 :])


def _parser() -> argparse.ArgumentParser:
    """Build the launcher argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Run a command with one exclusive worktree project-environment lock."
        ),
    )
    parser.add_argument(
        "--worktree",
        type=pth.Path,
        default=None,
        help="canonical worktree root; defaults to this script's repository",
    )
    parser.add_argument(
        "--lock-file",
        type=pth.Path,
        default=None,
        help="explicit lock file, for tests and diagnosis",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "seconds to wait for the lock before failing; "
            f"default {DEFAULT_TIMEOUT_SECONDS:g}"
        ),
    )
    parser.add_argument(
        "--try",
        dest="nonblocking",
        action="store_true",
        help="attempt the lock once and exit busy rather than waiting",
    )
    return parser


def _run_guarded(
    request: LockRequest,
    command: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
    *,
    timeout: float,
) -> int:
    """Acquire the worktree lock and run the command beneath it."""
    fd = _open_lock_file(request.lock_path)
    try:
        acquire_lock(fd, lock_path=request.lock_path, timeout=timeout)
    except LockTimeoutError:
        os.close(fd)
        print(
            f"[cuprum env-lock] gave up waiting for {request.lock_path}; "
            "the guarded command did not start",
            file=sys.stderr,
            flush=True,
        )
        return LOCK_TIMEOUT_EXIT
    try:
        child_environment = dict(environ)
        child_environment[MARKER_ENV] = _identity(request.lock_path)
        # The C API takes the flag positionally, and the descriptor must stay
        # open across exec for the lock to outlive this process.
        os.set_inheritable(
            fd,
            True,  # ruff: ignore[boolean-positional-value-in-call] - C API flag.
        )
        return _supervise(command, child_environment)
    finally:
        os.close(fd)


def run(
    argv: cabc.Sequence[str],
    *,
    environ: cabc.Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> int:
    """Run one guarded command and return its exit status.

    Parameters
    ----------
    argv : sequence of str
        Launcher options, the ``--`` separator, and the command.
    environ : collections.abc.Mapping of str to str, optional
        Environment for the command; defaults to the ambient environment.
    timeout : float, optional
        Lock-wait bound overriding ``--timeout``.

    Returns
    -------
    int
        The guarded command's status, or a launcher status for a refusal.

    Examples
    --------
    >>> run(["--worktree", "/repo", "--", "true"], environ={})  # doctest: +SKIP
    0
    """
    child_environment = dict(os.environ if environ is None else environ)
    try:
        options, command = _split_command(argv)
        parsed = _parser().parse_args(options)
        worktree = canonical_worktree(parsed.worktree)
        request = LockRequest(
            worktree=worktree,
            lock_path=lock_path_for(worktree, parsed.lock_file),
        )
        require_shared_environment(command, child_environment, worktree)
        if _marker_matches(child_environment, request):
            return _supervise(command, child_environment)
        bound = parsed.timeout if timeout is None else timeout
        if parsed.nonblocking:
            bound = 0.0
        return _run_guarded(request, command, child_environment, timeout=bound)
    except ConfigurationError as error:
        print(f"[cuprum env-lock] {error}", file=sys.stderr, flush=True)
        return CONFIGURATION_EXIT


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the launcher from the command line."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        return run(arguments)
    except ConfigurationError as error:
        print(f"[cuprum env-lock] {error}", file=sys.stderr, flush=True)
        return CONFIGURATION_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
