"""Destination resolution for archive member paths.

A destination is resolved after the output lock is held, so the reservation
check can compare it with the real output root and catch a symlink alias of
the lock entry. Resolution must also report a symlink loop as an invalid
destination, which Python 3.12 and 3.13 express differently; this module owns
that difference so the layout policy stays version-independent.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


if typ.TYPE_CHECKING:
    #: The member fields destination resolution reads. A structural alias
    #: rather than a class keeps this module independent of the layout policy
    #: that owns ``MemberPath``, avoiding an import cycle.
    type MemberParts = cabc.Iterable[typ.Any]


def _symlink_loop(name: str) -> ValueError:
    """Build the rejection for a destination that resolves through a loop."""
    return ValueError(f"archive member destination is a symlink loop: {name!r}")


def resolve_destination(destination: pth.Path, name: str) -> pth.Path:
    """Resolve a member destination, reporting a symlink loop as invalid."""
    try:
        resolved = destination.resolve()
    except RuntimeError as exc:
        # Python 3.12 raises RuntimeError here rather than an OSError.
        raise _symlink_loop(name) from exc
    # Python 3.13+ instead resolves a loop to the looping path, so a result that
    # is itself a link, or that exists only through one, is the same invalid
    # destination.
    if _is_unresolved_loop(destination, resolved):
        raise _symlink_loop(name)
    return resolved


def _is_unresolved_loop(destination: pth.Path, resolved: pth.Path) -> bool:
    """Return whether *resolved* is still a loop from *destination*."""
    if resolved.is_symlink():
        return not resolved.exists()
    return not resolved.exists() and _contains_symlink(destination)


def _contains_symlink(destination: pth.Path) -> bool:
    """Return whether any existing ancestor of *destination* is a symlink."""
    current = destination.parent
    while not current.is_symlink() and current != current.parent:
        current = current.parent
    return current.is_symlink()


def is_within(root: pth.Path, candidate: pth.Path) -> bool:
    """Return whether *candidate* is *root* or one of its descendants."""
    return candidate == root or root in candidate.parents


def require_directory_records_resolvable(
    *,
    output_dir: pth.Path,
    members: MemberParts,
) -> None:
    """Reject a directory record whose destination is a symlink loop.

    A directory record emits no staged output, so the publication preflight
    never examines it. Resolving it here, before the output directory exists,
    reports the loop even on an interpreter that resolves a loop to its own
    looping path instead of raising.

    Parameters
    ----------
    output_dir : pathlib.Path
        Destination root, which may not exist yet.
    members : MemberParts
        Validated archive members.

    Raises
    ------
    ValueError
        If a directory record's destination is a symlink loop.
    """  # ruff: ignore[docstring-extraneous-exception] - the callee raises this.
    root = output_dir.absolute()
    for member in members:
        if member.is_directory and member.parts:
            resolve_destination(root.joinpath(*member.parts), member.archive_name)
