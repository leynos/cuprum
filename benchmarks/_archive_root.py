"""Descriptor-relative creation of the benchmark artefact output root.

The output root is created one verified component at a time. Each existing
component is opened from its parent descriptor without following a symlink,
and only a missing component is created below a verified parent, so a writer
that swaps an ancestor for a symlink immediately before a ``mkdir`` is
rejected rather than followed.
"""

from __future__ import annotations

import typing as typ
from contextlib import contextmanager

from benchmarks._archive_fs import (
    close_descriptor,
    create_directory_entry,
    identity,
    open_anchor,
    open_directory_entry,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_NOT_SYMLINK_FREE = "output directory path is not symlink-free: {path}"


def _require_directory_component(
    parent_fd: int,
    part: str,
    output_root: pth.Path,
) -> int:
    """Open one component, translating a link or non-directory failure."""
    return open_directory_entry(
        parent_fd,
        part,
        path=output_root,
        message=_NOT_SYMLINK_FREE,
    )


def _recheck_opened_prefix(
    prefix: tuple[str, ...],
    identities: tuple[tuple[int, int], ...],
    *,
    output_root: pth.Path,
) -> None:
    """Reopen *prefix* below the filesystem root and compare identities."""
    current = open_anchor(output_root)
    try:
        for index, part in enumerate(prefix):
            child = _require_directory_component(current, part, output_root)
            close_descriptor(current)
            current = child
            if identity(current) != identities[index]:
                msg = f"output directory changed during creation: {output_root}"
                raise ValueError(msg)
    finally:
        close_descriptor(current)


def _open_or_create_root_component(
    parent_fd: int,
    part: str,
    output_root: pth.Path,
    *,
    opened: tuple[tuple[str, ...], tuple[tuple[int, int], ...]],
) -> int:
    """Open one root component, creating it without following a symlink."""
    try:
        return _require_directory_component(parent_fd, part, output_root)
    except FileNotFoundError:
        pass
    prefix, identities = opened
    if prefix:
        _recheck_opened_prefix(prefix, identities, output_root=output_root)
    create_directory_entry(parent_fd, part)
    return _require_directory_component(parent_fd, part, output_root)


@contextmanager
def create_output_root(output_root: pth.Path) -> cabc.Generator[int, None, None]:
    """Create the output-root chain relative to verified directory descriptors.

    The walk starts at the filesystem root, opens each existing component
    without following links, and creates only the missing suffix below a
    verified parent. A symlink swapped in before a creation is therefore
    rejected rather than followed.

    The yielded descriptor stays open across the caller's next step, so no
    path lookup can substitute a different directory in between. Holding the
    descriptor, rather than comparing a recorded identity afterwards, leaves
    no reuse window: an identity is only unique while the inode is live.

    Parameters
    ----------
    output_root : pathlib.Path
        Absolute output root to create.

    Yields
    ------
    int
        Descriptor for the created root, closed when the context exits.

    Raises
    ------
    ValueError
        If an existing component is a symlink or is not a directory.
    OSError
        If a component cannot be opened or created.
    """  # ruff: ignore[docstring-extraneous-exception] - helper preserves these errors.
    parts = output_root.parts[1:]
    if not parts:
        msg = f"output directory must name a directory below the anchor: {output_root}"
        raise ValueError(msg)
    current = open_anchor(output_root)
    identities: list[tuple[int, int]] = []
    try:
        for index, part in enumerate(parts):
            child = _open_or_create_root_component(
                current,
                part,
                output_root,
                opened=(tuple(parts[:index]), tuple(identities)),
            )
            close_descriptor(current)
            current = child
            identities.append(identity(current))
        yield current
    finally:
        close_descriptor(current)
