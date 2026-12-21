"""Removal of directories created by a benchmark artefact publication.

Created directories are removed deepest first through the pinned output root,
only when the entry still has the identity recorded at creation and is empty.
A directory whose identity was never established, changed, or could not be
removed is retained and reported so its surviving parent can still be synced.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import os
import typing as typ

from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


@dc.dataclass(slots=True)
class CreatedDirectoryRemoval:
    """Result of attempting to remove directories publication created.

    Attributes
    ----------
    removed : set[pathlib.Path]
        Directories this run verified and removed.
    failures : list[tuple[pathlib.Path, OSError]]
        Directories left in place with the reason removal was not possible.
        They are still returned to the caller so surviving parents can be
        synced before the failures are reported.
    """

    removed: set[pth.Path] = dc.field(default_factory=set)
    failures: list[tuple[pth.Path, OSError]] = dc.field(default_factory=list)
    parents: set[pth.Path] = dc.field(default_factory=set)
    interruption: BaseException | None = None


def remove_created_directories(
    directories: cabc.Mapping[pth.Path, tuple[int, int] | None],
    *,
    root_fd: int,
    output_root: pth.Path,
) -> CreatedDirectoryRemoval:
    """Remove *directories*, deepest first, when they are empty and unchanged.

    Parameters
    ----------
    directories : collections.abc.Mapping[pathlib.Path, tuple[int, int] or None]
        Directories created by publication, mapped to the device/inode identity
        recorded at creation. ``None`` means the identity could not be
        established, so the entry is retained and reported. A directory whose
        current identity differs, is already absent, or is non-empty is left
        in place.
    root_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root *directories* are relative to.

    Returns
    -------
    CreatedDirectoryRemoval
        The directories removed and the failures that retained the others.
    """
    result = CreatedDirectoryRemoval()
    try:
        _remove_directory_entries(
            result,
            directories,
            root_fd=root_fd,
            output_root=output_root,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - sync completed removals before reporting.
        result.interruption = exc
    return result


def _remove_directory_entries(
    result: CreatedDirectoryRemoval,
    directories: cabc.Mapping[pth.Path, tuple[int, int] | None],
    *,
    root_fd: int,
    output_root: pth.Path,
) -> None:
    """Remove each recorded directory while retaining progress on interruption."""
    for directory, expected in sorted(
        directories.items(),
        key=lambda item: len(item[0].parts),
        reverse=True,
    ):
        if expected is None:
            msg = f"created directory identity was never established: {directory}"
            result.failures.append((
                directory,
                OSError(errno.ESTALE, msg, str(directory)),
            ))
            continue
        try:
            result.parents.add(directory.parent)
            did_remove = _remove_created_directory(
                directory,
                expected,
                root_fd=root_fd,
                output_root=output_root,
            )
        except (OSError, ValueError) as exc:
            failure = (
                exc
                if isinstance(exc, OSError)
                else OSError(errno.ESTALE, str(exc), str(directory))
            )
            if not isinstance(exc, OSError):
                failure.__cause__ = exc
            result.failures.append((directory, failure))
            continue
        except BaseException:
            _record_interrupted_removal(result, directory, root_fd, output_root)
            raise
        if did_remove:
            result.removed.add(directory)


def _record_interrupted_removal(
    result: CreatedDirectoryRemoval,
    directory: pth.Path,
    root_fd: int,
    output_root: pth.Path,
) -> None:
    """Record confirmed post-interruption absence without hiding probe failures."""
    try:
        relative = directory.relative_to(output_root)
        with open_existing_parent(
            root_fd,
            relative.parts[:-1],
            destination=directory,
        ) as parent_fd:
            if parent_fd is None:
                return
            try:
                os.stat(directory.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                result.removed.add(directory)
    except (OSError, ValueError) as error:
        failure = OSError(
            errno.ESTALE, f"cannot inspect interrupted removal {directory}: {error}"
        )
        failure.__cause__ = error
        result.failures.append((directory, failure))


def _rmdir_owned_entry(
    parent_fd: int,
    name: str,
    expected: tuple[int, int],
) -> bool:
    """Remove *name* below *parent_fd* when it is the unchanged empty entry."""
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if (status.st_dev, status.st_ino) != expected:
        msg = f"created directory changed before removal: {name}"
        raise OSError(errno.ESTALE, msg, name)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return False
    return True


def _remove_created_directory(
    directory: pth.Path,
    expected: tuple[int, int],
    *,
    root_fd: int,
    output_root: pth.Path,
) -> bool:
    """Remove one created directory, returning whether it was removed."""
    try:
        relative = directory.relative_to(output_root)
    except ValueError as exc:
        msg = f"created directory is outside the output root: {directory}"
        raise OSError(errno.EINVAL, msg, str(directory)) from exc
    with open_existing_parent(
        root_fd,
        relative.parts[:-1],
        destination=directory,
    ) as parent_fd:
        if parent_fd is None:
            return False
        return _rmdir_owned_entry(parent_fd, directory.name, expected)
