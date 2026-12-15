"""Prove the lock wait and redirection policy with generated inputs.

The fixed scenarios live in `test_ci_environment_lock_policy_contract.py`.
This module carries the Hypothesis properties: every finite bound terminates,
no attempt follows the deadline, generated redirection forms are refused while
the protected path is accepted, and a generated uv option grammar matches the
policy's accept-or-refuse decision.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import itertools
import pathlib as pth

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from scripts import environment_lock as guard
from tests.helpers.environment_lock_fixture import make_guard_worktree


@dc.dataclass(slots=True)
class _WaitState:
    """Clock, attempts, and reports for one injected acquisition."""

    now: float = 0.0
    tries: int = 0
    reports: list[tuple[pth.Path, float]] = dc.field(default_factory=list)


@given(
    timeout=st.floats(
        min_value=0.0,
        max_value=1000.0,
        allow_nan=False,
        allow_infinity=False,
    )
)
def test_a_finite_timeout_always_bounds_the_wait(timeout: float) -> None:
    """Every finite non-negative bound ends in LockTimeoutError at the deadline."""
    state = _WaitState()

    def sleep(seconds: float) -> None:
        """Advance the injected clock."""
        state.now += seconds

    hooks = guard.WaitHooks(
        try_lock=lambda _fd: False,
        clock=lambda: state.now,
        sleep=sleep,
        report=lambda _path, _timeout: None,
    )
    with pytest.raises(guard.LockTimeoutError):
        guard.acquire_lock(
            -1,
            lock_path=pth.Path("lock"),
            timeout=timeout,
            hooks=hooks,
        )
    assert state.now <= timeout + 1e-9, (
        f"the wait exceeded its bound: {state.now} > {timeout}"
    )


_CASE = itertools.count()
_UV_GLOBAL_PREFIX = st.lists(
    st.sampled_from([("--python", "3.13"), ("--frozen",), ("--no-sync",)]),
    max_size=3,
)


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    prefix=_UV_GLOBAL_PREFIX,
    option=st.sampled_from(["--project", "--directory"]),
    value=st.sampled_from(["elsewhere", "../elsewhere", "/elsewhere"]),
)
def test_every_generated_uv_redirect_is_refused(
    tmp_path: pth.Path,
    prefix: list[tuple[str, ...]],
    option: str,
    value: str,
) -> None:
    """A redirect is refused after any generated global-option prefix."""
    root = make_guard_worktree(tmp_path / f"case-{next(_CASE)}")
    arguments = [item for part in prefix for item in part]
    command = ["uv", *arguments, option, value, "run", "pytest"]
    with pytest.raises(guard.ConfigurationError):
        guard.require_shared_environment(
            command, {}, root, options=guard.PolicyOptions(cwd=root)
        )


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(prefix=_UV_GLOBAL_PREFIX)
def test_generated_protected_redirect_is_accepted(
    tmp_path: pth.Path,
    prefix: list[tuple[str, ...]],
) -> None:
    """The guarded worktree remains an accepted project path."""
    root = make_guard_worktree(tmp_path / f"case-{next(_CASE)}")
    arguments = [item for part in prefix for item in part]
    command = ["uv", *arguments, "--project", str(root), "run", "pytest"]
    guard.require_shared_environment(
        command, {}, root, options=guard.PolicyOptions(cwd=root)
    )


@given(
    outcomes=st.lists(st.booleans(), min_size=1, max_size=20),
    timeout=st.floats(min_value=0.001, max_value=10.0),
    overshoot=st.floats(min_value=0.0, max_value=1.0),
)
def test_the_wait_never_takes_a_lock_after_the_deadline(
    outcomes: list[bool],
    timeout: float,
    overshoot: float,
) -> None:
    """No lock attempt happens after the bound, and contention reports once."""
    state = _WaitState()
    attempts = iter(outcomes)
    attempts_at: list[float] = []

    def try_lock(_fd: int) -> bool:
        """Record the attempt time and follow the generated outcome."""
        attempts_at.append(state.now)
        return next(attempts, False)

    def sleep(seconds: float) -> None:
        """Advance the injected clock, optionally past the deadline."""
        state.now += seconds + overshoot

    hooks = guard.WaitHooks(
        try_lock=try_lock,
        clock=lambda: state.now,
        sleep=sleep,
        report=lambda _path, _timeout: state.reports.append((
            pth.Path("lock"),
            timeout,
        )),
    )
    with contextlib.suppress(guard.LockTimeoutError):
        guard.acquire_lock(-1, lock_path=pth.Path("lock"), timeout=timeout, hooks=hooks)
    assert all(attempt < timeout for attempt in attempts_at), (
        f"a lock attempt followed the deadline: {attempts_at} >= {timeout}"
    )
    assert len(state.reports) <= 1, f"contention was reported more than once: {state}"


_UV_GLOBALS = st.sampled_from([
    ("--python", "3.13"),
    ("--python-preference", "only-system"),
    ("--cache-dir", "uv-cache"),
    ("--config-file", "uv.toml"),
    ("--frozen",),
    ("--no-sync",),
    ("--isolated",),
])

_UV_ENVIRONMENT_CASES = (
    "none",
    "python",
    "protected-environment",
    "foreign-environment",
    "protected-project",
    "foreign-project",
    "protected-workdir",
    "foreign-workdir",
    "protected-virtual",
    "foreign-virtual",
    "active",
)


@dc.dataclass(frozen=True, slots=True)
class _UvCase:
    """One generated uv invocation and the environment scenario it uses."""

    globals_: tuple[tuple[str, ...], ...]
    redirect_option: str
    redirect_foreign: bool
    equals_form: bool
    after_subcommand: bool
    subcommand: str
    clear: bool
    separator: bool
    venv_path: str
    environment: str
    command_active: bool


_UV_CASE = st.builds(
    _UvCase,
    globals_=st.lists(_UV_GLOBALS, max_size=3).map(tuple),
    redirect_option=st.sampled_from(["--project", "--directory"]),
    redirect_foreign=st.booleans(),
    equals_form=st.booleans(),
    after_subcommand=st.booleans(),
    subcommand=st.sampled_from(["run", "sync", "venv"]),
    clear=st.booleans(),
    separator=st.booleans(),
    venv_path=st.sampled_from(["none", "protected", "foreign"]),
    environment=st.sampled_from(_UV_ENVIRONMENT_CASES),
    command_active=st.booleans(),
)


def _uv_environment(
    case: str,
    root: pth.Path,
) -> tuple[dict[str, str], bool, bool]:
    """Return a generated environment and its policy consequences.

    Returns
    -------
    tuple of (dict, bool, bool)
        The environment mapping, whether it keeps the command inside the
        worktree, and whether its ``VIRTUAL_ENV`` names a foreign environment.
    """
    protected = str((root / ".venv").resolve())
    foreign_environment = str((root / "other-venv").resolve())
    foreign_tree = str((root / "packages").resolve())
    cases: dict[str, tuple[dict[str, str], bool, bool]] = {
        "none": ({}, True, False),
        "python": ({"UV_PYTHON": "3.13"}, True, False),
        "protected-environment": (
            {"UV_PROJECT_ENVIRONMENT": protected},
            True,
            False,
        ),
        "foreign-environment": (
            {"UV_PROJECT_ENVIRONMENT": foreign_environment},
            False,
            False,
        ),
        "protected-project": ({"UV_PROJECT": str(root)}, True, False),
        "foreign-project": ({"UV_PROJECT": foreign_tree}, False, False),
        "protected-workdir": ({"UV_WORKING_DIR": str(root)}, True, False),
        "foreign-workdir": ({"UV_WORKING_DIR": foreign_tree}, False, False),
        "protected-virtual": ({"VIRTUAL_ENV": protected}, True, False),
        "foreign-virtual": ({"VIRTUAL_ENV": foreign_environment}, True, True),
        "active": ({"UV_ACTIVE": "1"}, True, False),
    }
    return cases[case]


def _uv_tail(case: _UvCase, protected: str, foreign_path: str) -> list[str]:
    """Return the generated subcommand words including any venv path."""
    if case.subcommand == "run":
        return ["run", "pytest"]
    if case.subcommand == "sync":
        return ["sync"]
    path = {
        "none": None,
        "protected": protected,
        "foreign": foreign_path,
    }[case.venv_path]
    return [
        "venv",
        *(["--clear"] if case.clear else []),
        *(["--"] if case.separator else []),
        *([path] if path is not None else []),
    ]


def _uv_command(case: _UvCase, root: pth.Path) -> list[str]:
    """Build the argv the generated case describes."""
    protected = str((root / ".venv").resolve())
    foreign_path = str((root / "other-venv").resolve())
    value = foreign_path if case.redirect_foreign else str(root)
    redirect = (
        (f"{case.redirect_option}={value}",)
        if case.equals_form
        else (case.redirect_option, value)
    )
    words = [word for form in case.globals_ for word in form]
    if case.command_active:
        words.append("--active")
    tail = _uv_tail(case, protected, foreign_path)
    if case.after_subcommand:
        return ["uv", *words, tail[0], *redirect, *tail[1:]]
    return ["uv", *words, *redirect, *tail]


def _uv_case_is_refused(
    case: _UvCase,
    *,
    environment_ok: bool,
    virtual_foreign: bool,
) -> bool:
    """Return whether the policy must refuse the generated case."""
    active = case.command_active or case.environment == "active"
    return (
        case.redirect_foreign
        or (case.subcommand == "venv" and case.venv_path == "foreign")
        or not environment_ok
        or (active and virtual_foreign)
    )


@settings(
    suppress_health_check=[HealthCheck.function_scoped_fixture],
    deadline=None,
)
@given(case=_UV_CASE)
def test_generated_uv_invocations_follow_the_redirection_policy(
    tmp_path: pth.Path,
    case: _UvCase,
) -> None:
    """Accepted generated commands stay protected; every redirect is refused."""
    root = make_guard_worktree(tmp_path / f"case-{next(_CASE)}")
    command = _uv_command(case, root)
    environment, environment_ok, virtual_foreign = _uv_environment(
        case.environment,
        root,
    )
    if _uv_case_is_refused(
        case,
        environment_ok=environment_ok,
        virtual_foreign=virtual_foreign,
    ):
        with pytest.raises(guard.ConfigurationError):
            guard.require_shared_environment(
                command, environment, root, options=guard.PolicyOptions(cwd=root)
            )
        return
    try:
        guard.require_shared_environment(
            command, environment, root, options=guard.PolicyOptions(cwd=root)
        )
    except guard.ConfigurationError as error:
        pytest.fail(
            f"the policy refused a command the model accepts: {command} "
            f"with {environment}: {error}"
        )
