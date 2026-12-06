"""Decide whether a guarded command stays inside its locked worktree.

The launcher must not acquire a worktree lock and then run uv against a
different project environment. This module owns that policy: it canonicalizes
the worktree, derives the lock path, and rejects every supported uv input that
would redirect the command to another project, working directory, active
environment, or project environment. It imports only the standard library so
it remains safe to load before the protected environment is acquired.
"""

from __future__ import annotations

import dataclasses as dc
import os
import pathlib as pth
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = (
    "LOCK_RELATIVE",
    "ConfigurationError",
    "LockRequest",
    "canonical_worktree",
    "lock_path_for",
    "require_shared_environment",
)

#: The lock location, relative to the worktree root. ``.cache`` is ignored by
#: Git and survives ``make clean``.
LOCK_RELATIVE = pth.Path(".cache") / "cuprum-environment.lock"

#: uv options that select a project or working directory other than the
#: guarded worktree.
_REDIRECTING_OPTIONS = ("--project", "--directory")

#: uv environment variables that select a project or working directory.
_REDIRECTING_ENVIRONMENT = ("UV_PROJECT", "UV_WORKING_DIR")

#: Environment variable that redirects the project environment.
_ENVIRONMENT_REDIRECT = "UV_PROJECT_ENVIRONMENT"

#: Values that do not enable a presence-based uv switch.
_INACTIVE_VALUES = frozenset({"", "0", "false", "no", "off"})

#: uv options that consume the following argument. Global options are included
#: so the subcommand can be found after them, and ``uv venv``'s local options
#: are included so their values are not mistaken for the environment path.
_VALUE_OPTIONS = frozenset({
    "-f",
    "-i",
    "-p",
    "--allow-insecure-host",
    "--cache-dir",
    "--color",
    "--config-file",
    "--default-index",
    "--directory",
    "--exclude-newer",
    "--exclude-newer-package",
    "--extra-index-url",
    "--find-links",
    "--index",
    "--index-strategy",
    "--index-url",
    "--keyring-provider",
    "--link-mode",
    "--prompt",
    "--project",
    "--python",
    "--python-preference",
    "--refresh-package",
})


class ConfigurationError(RuntimeError):
    """The guarded command would escape the locked project environment."""


@dc.dataclass(frozen=True, slots=True)
class LockRequest:
    """The canonical worktree and the lock that protects its environment.

    Attributes
    ----------
    worktree : pathlib.Path
        Canonicalized worktree root containing ``pyproject.toml``.
    lock_path : pathlib.Path
        Canonicalized lock file path for that worktree.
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
        Root supplied by the caller, or ``None`` to derive it from this module.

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


def _uv_subcommand_position(
    command: cabc.Sequence[str],
) -> tuple[str | None, int | None]:
    """Return uv's subcommand and its index, after leading global options."""
    index = 1
    while index < len(command):
        argument = command[index]
        if argument == "--":
            return None, None
        if argument.startswith("-"):
            index += 2 if argument in _VALUE_OPTIONS else 1
            continue
        return argument, index
    return None, None


def _uv_subcommand(command: cabc.Sequence[str]) -> str | None:
    """Return uv's subcommand, after any leading global options."""
    return _uv_subcommand_position(command)[0]


def _check_working_directory(
    worktree: pth.Path,
    *,
    cwd: pth.Path | None,
) -> None:
    """Reject a guarded uv command whose cwd would select another project."""
    _require_same(
        label="current working directory",
        actual=(cwd or pth.Path.cwd()).resolve(),
        expected=worktree,
    )


def _check_protected_environment(worktree: pth.Path) -> None:
    """Reject a worktree ``.venv`` that resolves outside the worktree."""
    protected = _protected_environment(worktree)
    if not protected.is_relative_to(worktree.resolve()):
        message = (
            f"the worktree .venv resolves outside the guarded worktree: {protected}"
        )
        raise ConfigurationError(message)


def _check_venv_path(
    command: cabc.Sequence[str],
    worktree: pth.Path,
) -> None:
    """Reject ``uv venv`` with a positional environment outside the worktree."""
    subcommand, position = _uv_subcommand_position(command)
    if subcommand != "venv" or position is None:
        return
    index = position + 1
    while index < len(command):
        argument = command[index]
        if argument == "--":
            index += 1
            if index < len(command):
                _require_same(
                    label="uv venv path",
                    actual=_resolve_within(command[index], worktree),
                    expected=_protected_environment(worktree),
                )
            return
        if argument.startswith("-"):
            index += 2 if argument in _VALUE_OPTIONS else 1
            continue
        _require_same(
            label="uv venv path",
            actual=_resolve_within(argument, worktree),
            expected=_protected_environment(worktree),
        )
        return


def _redirecting_option(
    command: cabc.Sequence[str],
    index: int,
    worktree: pth.Path,
) -> int | None:
    """Return the next index after a rejected option, or ``None``."""
    for option in _REDIRECTING_OPTIONS:
        found = _option_value(command, option, index)
        if found is None:
            continue
        value, next_index = found
        _require_same(
            label=option,
            actual=_resolve_within(value, worktree),
            expected=worktree,
        )
        return next_index
    return None


def _check_argument_redirection(
    command: cabc.Sequence[str],
    worktree: pth.Path,
) -> None:
    """Reject uv argv that selects another project or working directory."""
    _check_venv_path(command, worktree)
    index = 1
    while index < len(command):
        if command[index] == "--":
            return
        next_index = _redirecting_option(command, index, worktree)
        index = index + 1 if next_index is None else next_index


def _check_active_environment(
    environ: cabc.Mapping[str, str],
    command: cabc.Sequence[str],
    worktree: pth.Path,
) -> None:
    """Reject ``--active``/``UV_ACTIVE`` with a foreign ``VIRTUAL_ENV``."""
    arguments = list(command)
    boundary = arguments.index("--") if "--" in arguments else len(arguments)
    active = "--active" in arguments[:boundary] or _is_active(environ.get("UV_ACTIVE"))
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
    *,
    cwd: pth.Path | None = None,
) -> None:
    """Reject any redirection that would escape the locked worktree.

    Parameters
    ----------
    command : collections.abc.Sequence of str
        The guarded argv, whose first element is the program.
    environ : collections.abc.Mapping of str to str
        The environment the guarded command would inherit.
    worktree : pathlib.Path
        The canonical worktree root the lock protects.
    cwd : pathlib.Path, optional
        Working directory uv would discover the project from. Defaults to the
        process's current directory; tests inject it.

    Raises
    ------
    ConfigurationError
        If uv would use a project, working directory, active environment, or
        project environment other than the guarded worktree's.
    """  # ruff: ignore[docstring-extraneous-exception] - the refusal propagates from helpers.
    if not _uv_program(command):
        return
    _check_working_directory(worktree, cwd=cwd)
    _check_protected_environment(worktree)
    _check_environment_redirection(environ, worktree)
    _check_argument_redirection(command, worktree)
    _check_active_environment(environ, command, worktree)
