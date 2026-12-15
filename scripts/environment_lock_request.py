"""The value objects shared by the launcher and its policy.

Separating these dataclasses keeps the policy module within the module-size
limit. They are standard-library-only and safe to load before the protected
project environment exists.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth


@dc.dataclass(frozen=True, slots=True)
class PolicyOptions:
    """Optional context for one guarded-command policy check.

    Attributes
    ----------
    cwd : pathlib.Path, optional
        Working directory uv would discover the project from.
    grouped : bool, optional
        Whether the command is a guarded shell script that runs uv itself.
    """

    cwd: pth.Path | None = None
    grouped: bool = False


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
