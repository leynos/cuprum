"""Destination resolution for archive member paths.

A destination is resolved after the output lock is held, so the reservation
check can compare it with the real output root and catch a symlink alias of
the lock entry. Resolution must also report a symlink loop as an invalid
destination, which Python 3.12 and 3.13 express differently; this module owns
that difference so the layout policy stays version-independent.
"""

from __future__ import annotations

import errno
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


if typ.TYPE_CHECKING:
    #: The member fields destination resolution reads. The concrete type is
    #: imported only for checking: ``_archive_layout`` imports this module at
    #: runtime, so a runtime import here would close the cycle.
    from benchmarks._archive_layout import MemberPath

    type MemberParts = cabc.Iterable[MemberPath]


_SYMLINK_LOOP = "archive member destination is a symlink loop: {name!r}"
_ESCAPES = "extraction destination escapes output directory: {destination}"


def resolve_destination(destination: pth.Path, name: str) -> pth.Path:
    """Resolve a member destination, classifying the outcome strictly.

    The result follows every symlink on the way, including one whose target does
    not exist yet, so a link that aliases a reserved path is detectable. The
    first lookup is strict: only that form reports a loop as `ELOOP` rather than
    silently returning the looping path, and an unsearchable ancestor as
    `EACCES` rather than as an absent destination. A genuinely missing
    destination is expected — publication creates it — so it is resolved
    non-strictly afterwards.

    Parameters
    ----------
    destination : pathlib.Path
        Absolute member destination to resolve.
    name : str
        Member name used in the loop diagnostic.

    Returns
    -------
    pathlib.Path
        The resolved destination.

    Raises
    ------
    ValueError
        If the destination resolves through a symlink loop, or a regular file
        sits on its walk.
    OSError
        If a component cannot be searched.
    """  # ruff: ignore[docstring-extraneous-exception] - callees raise these.
    try:
        return destination.resolve(strict=True)
    except RuntimeError as exc:
        # Python 3.12 raises RuntimeError rather than OSError for a loop.
        msg = _SYMLINK_LOOP.format(name=name)
        raise ValueError(msg) from exc
    except OSError as exc:
        _raise_for_classified(exc, destination, name=name)
    return destination.resolve()


def _raise_for_classified(
    exc: OSError,
    destination: pth.Path,
    *,
    name: str,
) -> None:
    """Translate the classified failures, and re-raise anything else.

    Raises
    ------
    ValueError
        For a symlink loop or a regular file on the walk.
    OSError
        For any other failure, such as an unsearchable component.
    """  # ruff: ignore[docstring-extraneous-exception] - re-raises the input.
    if exc.errno == errno.ELOOP:
        msg = _SYMLINK_LOOP.format(name=name)
        raise ValueError(msg) from exc
    if exc.errno == errno.ENOTDIR:
        msg = _ESCAPES.format(destination=destination)
        raise ValueError(msg) from exc
    if exc.errno != errno.ENOENT:
        raise exc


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
    # Resolve the root once, so the checked destination is the one publication
    # will use: the caller may have supplied a symlink, which is followed once.
    root = resolve_destination(output_dir, str(output_dir))
    for member in members:
        if member.is_directory and member.parts:
            resolve_destination(root.joinpath(*member.parts), member.archive_name)
