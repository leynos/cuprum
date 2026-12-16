"""Path-chain verification for benchmark artefact publication.

Every verifier rewalks an absolute path from the filesystem root without
following a symlink. Compare the reopened directory identities with the ones
recorded before a mutation, so a moved or replaced ancestor aborts before the
caller writes through it.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from benchmarks._archive_fs import (
    close_descriptor,
    identity,
    open_anchor,
    open_directory_entry,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_PATH_CHANGED = "output directory path changed during extraction: {path}"


def _rewalk(root: pth.Path, parts: cabc.Sequence[str], *, path: pth.Path) -> int:
    """Reopen *root* then *parts*, returning a descriptor the caller closes."""
    current = open_anchor(root)
    try:
        for part in (*root.parts[1:], *parts):
            child = open_directory_entry(
                current,
                part,
                path=path,
                message=_PATH_CHANGED,
            )
            close_descriptor(current)
            current = child
    except BaseException:
        close_descriptor(current)
        raise
    return current


def verify_path_chain(path: pth.Path, expected: tuple[int, int]) -> None:
    """Rewalk an absolute *path* from the filesystem root without following links.

    Parameters
    ----------
    path : pathlib.Path
        Absolute path to rewalk. The first component is the anchor (``/``), so
        a relative path would silently drop its leading directory.
    expected : tuple[int, int]
        Device and inode identity the final directory must still report.

    Raises
    ------
    ValueError
        If a component is a symlink, is not a directory, or the final
        directory no longer has *expected* identity.
    OSError
        If a path component cannot be opened.
    """  # ruff: ignore[docstring-extraneous-exception] - helper preserves these errors.
    descriptor = _rewalk(path, (), path=path)
    try:
        if identity(descriptor) != expected:
            msg = f"output directory changed during extraction: {path}"
            raise ValueError(msg)
    finally:
        close_descriptor(descriptor)


@dc.dataclass(frozen=True, slots=True)
class _ExpectedChain:
    """The recorded identities a rewalk must reproduce.

    Attributes
    ----------
    destination : pathlib.Path
        Path used in diagnostics.
    names : tuple[str, ...]
        Components below the root that were previously opened.
    expected : tuple[tuple[int, int], ...]
        Device and inode identity recorded for each component in *names*.
    expected_root : tuple[int, int] or None
        Identity the root must still report, checked on the descriptor that
        opens the first descendant.
    """

    destination: pth.Path
    names: tuple[str, ...]
    expected: tuple[tuple[int, int], ...]
    expected_root: tuple[int, int] | None


def _require_matching_lengths(
    destination: pth.Path,
    *,
    names: cabc.Sequence[str],
    expected: cabc.Sequence[tuple[int, int]],
) -> None:
    """Reject an identity chain that does not describe every component."""
    if len(expected) != len(names):
        msg = f"identity chain length mismatch for {destination}"
        raise ValueError(msg)


def _require_component_identities(
    root: pth.Path,
    *,
    chain: _ExpectedChain,
) -> None:
    """Reopen each of *names* below *root* and reject a changed identity."""
    current = _rewalk(root, (), path=chain.destination)
    try:
        # The root is checked on the descriptor that opens the first child, so
        # a replacement root path cannot supply the descendants.
        if chain.expected_root is not None and identity(current) != chain.expected_root:
            msg = f"output directory changed during extraction: {root}"
            raise ValueError(msg)
        for index, part in enumerate(chain.names):
            child = open_directory_entry(
                current,
                part,
                path=chain.destination,
                message=_PATH_CHANGED,
            )
            close_descriptor(current)
            current = child
            if identity(current) != chain.expected[index]:
                msg = f"output directory changed during extraction: {chain.destination}"
                raise ValueError(msg)
    finally:
        close_descriptor(current)


def _require_below_root(parent: pth.Path, *, root: pth.Path) -> None:
    """Reject a parent path that is not *root* or a descendant of it."""
    if root.parts != parent.parts[: len(root.parts)]:
        msg = f"destination parent is not below the output root: {parent}"
        raise ValueError(msg)


def _require_identity(
    descriptor: int,
    expected: tuple[int, int],
    subject: str,
) -> None:
    """Reject a descriptor whose identity differs from *expected*."""
    if identity(descriptor) != expected:
        msg = f"{subject} changed during extraction"
        raise ValueError(msg)


def verify_parent_within_root(
    parent: pth.Path,
    expected_parent: tuple[int, int],
    *,
    root: pth.Path,
    expected_root: tuple[int, int],
) -> None:
    """Rewalk *parent* from the anchor, checking the root and parent together.

    One walk proves that the directory chain reaching *parent* passes through
    the expected root. Checking the root in a separate traversal would accept a
    parent moved beneath a replacement root between the two walks.

    Parameters
    ----------
    parent : pathlib.Path
        Absolute member-parent directory.
    expected_parent : tuple[int, int]
        Device and inode identity *parent* must still report.
    root : pathlib.Path
        Locked output root, an ancestor of *parent*.
    expected_root : tuple[int, int]
        Device and inode identity *root* must still report.

    Raises
    ------
    ValueError
        If a component is a symlink or is not a directory, or either the root
        or the parent changed identity.
    OSError
        If a component cannot be opened.
    """  # ruff: ignore[docstring-extraneous-exception] - helper preserves these errors.
    _require_below_root(parent, root=root)
    root_depth = len(root.parts) - 1
    current = open_anchor(parent)
    try:
        for index, part in enumerate(parent.parts[1:], start=1):
            child = open_directory_entry(
                current,
                part,
                path=parent,
                message=_PATH_CHANGED,
            )
            close_descriptor(current)
            current = child
            if index == root_depth:
                _require_identity(current, expected_root, f"output directory: {root}")
        _require_identity(
            current,
            expected_parent,
            f"destination directory: {parent}",
        )
    finally:
        close_descriptor(current)


def verify_opened_chain(
    root: pth.Path,
    *,
    names: cabc.Sequence[str],
    expected: cabc.Sequence[tuple[int, int]],
    expected_root: tuple[int, int] | None = None,
) -> None:
    """Reopen *names* below *root* and compare each directory's identity.

    Parameters
    ----------
    root : pathlib.Path
        Absolute, already created output root.
    names : collections.abc.Sequence[str]
        Components below *root* that were previously opened.
    expected : collections.abc.Sequence[tuple[int, int]]
        Device and inode identity recorded for each component in *names*, in
        order.
    expected_root : tuple[int, int] or None
        Device and inode identity *root* must still report. When supplied, the
        root is checked inside the same walk that opens the descendants, so no
        second root traversal is needed.

    Raises
    ------
    ValueError
        If a component is a symlink or is not a directory, or its identity
        changed.
    OSError
        If a component cannot be opened.
    """  # ruff: ignore[docstring-extraneous-exception] - helper preserves these errors.
    destination = root.joinpath(*names)
    _require_matching_lengths(destination, names=names, expected=expected)
    _require_component_identities(
        root,
        chain=_ExpectedChain(
            destination=destination,
            names=tuple(names),
            expected=tuple(expected),
            expected_root=expected_root,
        ),
    )
