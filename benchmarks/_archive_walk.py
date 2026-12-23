"""Directory-chain walks over the artefact extraction boundary.

The primitives that own the raw ``dir_fd`` calls live in
:mod:`benchmarks._archive_fs`; this module composes them into the two chain
walks extraction needs. Opening an existing parent yields ``None`` when the
chain is absent, and creating a chain runs a caller-supplied recheck before
each component that is about to appear, so a moved prefix is refused before
the next directory is created in the wrong tree.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_fs import (
    create_directory_entry,
    identity,
    open_directory_entry,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_PATH_CHANGED = "extraction destination escapes output directory: {path}"

#: Callback invoked before each component creation with the components opened
#: so far and their device/inode identities.
type ChainRecheck = cabc.Callable[
    [tuple[str, ...], tuple[tuple[int, int], ...]],
    None,
]

#: Callback invoked with the opened components, identity of each directory a
#: walk creates (``None`` immediately after creation, before the identity is
#: known), and the parent directory's identity. The caller removes only what
#: it can verify and reports a creation whose identity could not be established.
type ChainCreated = cabc.Callable[
    [tuple[str, ...], tuple[int, int] | None, tuple[int, int]],
    None,
]


@dc.dataclass(frozen=True, slots=True)
class _ChainRequest:
    """One directory-chain walk request.

    Attributes
    ----------
    destination : pathlib.Path
        Destination used in diagnostics.
    create : bool
        Whether missing components should be created.
    recheck : ChainRecheck or None
        Called with the already-opened parent components and their identities
        before each creation, so a moved nested parent is detected before the
        next directory appears in the wrong tree.
    on_created : ChainCreated or None
        Called with the opened components, identity of each directory this
        walk creates, and its parent's identity.
    """

    destination: pth.Path
    create: bool
    recheck: ChainRecheck | None = None
    on_created: ChainCreated | None = None


def _close_child_after_failure(error: BaseException, descriptor: int) -> None:
    """Close *descriptor*, noting a close failure instead of replacing *error*."""
    try:
        os.close(descriptor)
    except BaseException as close_error:  # ruff: ignore[blind-except] - preserve primary
        error.add_note(f"descriptor {descriptor} could not be closed: {close_error}")


def _register_created(
    request: _ChainRequest,
    parts: tuple[str, ...],
    observed: tuple[int, int] | None,
    parent_observed: tuple[int, int],
) -> None:
    """Report a created component when the caller supplied a callback."""
    if request.on_created is not None:
        request.on_created(parts, observed, parent_observed)


def _create_missing_child(
    parent_fd: int,
    name: str,
    *,
    request: _ChainRequest,
    opened: tuple[tuple[str, ...], tuple[tuple[int, int], ...]],
) -> int:
    """Create and open *name*, registering its creation before the open."""
    prefix, identities = opened
    if request.recheck is not None:
        request.recheck(prefix, identities)
    parent_observed = identity(parent_fd)
    created = create_directory_entry(parent_fd, name)
    parts = (*prefix, name)
    if created:
        # Record the creation before the next fallible call, with no identity
        # yet, so a failure while opening it cannot strand an unowned entry.
        _register_created(request, parts, None, parent_observed)
    child = open_directory_entry(
        parent_fd,
        name,
        path=request.destination,
        message=_PATH_CHANGED,
    )
    try:
        child_observed = identity(child)
        if created:
            _register_created(request, parts, child_observed, parent_observed)
    except BaseException as error:
        _close_child_after_failure(error, child)
        raise
    return child


def _open_child_directory(
    parent_fd: int,
    name: str,
    *,
    request: _ChainRequest,
    opened: tuple[tuple[str, ...], tuple[tuple[int, int], ...]],
) -> int:
    """Open *name* below *parent_fd*, creating it only if it is missing."""
    try:
        return open_directory_entry(
            parent_fd,
            name,
            path=request.destination,
            message=_PATH_CHANGED,
        )
    except FileNotFoundError:
        if not request.create:
            raise
    # Only a component that is actually about to appear needs the recheck and
    # a create attempt, so an unchanged existing chain costs one open per
    # component instead of a prefix walk and an `mkdir` per file.
    return _create_missing_child(parent_fd, name, request=request, opened=opened)


@contextmanager
def open_directory_chain(
    root_fd: int,
    parts: cabc.Sequence[str],
    *,
    request: _ChainRequest,
) -> cabc.Generator[int, None, None]:
    """Open the directory named by *parts* below *root_fd*.

    When the request asks to create and supplies a recheck, that callback runs
    with the already-opened parent components before every component creation,
    so a moved nested parent is detected before the next directory appears in
    the wrong tree.

    Parameters
    ----------
    root_fd : int
        Borrowed descriptor for the already-verified root. It is not closed.
    parts : collections.abc.Sequence[str]
        Single components resolved relative to *root_fd*.
    request : _ChainRequest
        Whether to create missing components and the diagnostic destination.

    Yields
    ------
    int
        Descriptor for the final directory, valid only inside the context. The
        context closes it, so the caller must not.
    """
    current = os.dup(root_fd)
    # Identities are only consumed by a recheck, which only a creating walk
    # supplies, so a read-only walk records nothing.
    tracking = request.create and request.recheck is not None
    identities: list[tuple[int, int]] = []
    try:
        for index, part in enumerate(parts):
            child = _open_child_directory(
                current,
                part,
                request=request,
                opened=(tuple(parts[:index]), tuple(identities)),
            )
            os.close(current)
            current = child
            if tracking:
                identities.append(identity(current))
        yield current
    finally:
        os.close(current)


def _open_existing_component(
    parent_fd: int,
    part: str,
    *,
    destination: pth.Path,
) -> int | None:
    """Open one existing component, returning ``None`` when it is absent."""
    try:
        return open_directory_entry(
            parent_fd,
            part,
            path=destination,
            message=_PATH_CHANGED,
        )
    except FileNotFoundError:
        return None


@contextmanager
def open_existing_parent(
    root_fd: int,
    parts: cabc.Sequence[str],
    *,
    destination: pth.Path,
) -> cabc.Generator[int | None, None, None]:
    """Open an existing parent directory, yielding ``None`` when it is absent.

    Parameters
    ----------
    root_fd : int
        Borrowed descriptor for the already-verified root. It is not closed.
    parts : collections.abc.Sequence[str]
        Single components resolved relative to *root_fd*.
    destination : pathlib.Path
        Destination used in the escape diagnostic.

    Yields
    ------
    int or None
        Descriptor for the deepest existing component, valid only inside the
        context and closed by it, or ``None`` when any component is absent.
    """
    current: int | None = os.dup(root_fd)
    try:
        for part in parts:
            if current is None:
                break
            child = _open_existing_component(
                current,
                part,
                destination=destination,
            )
            if child is None:
                os.close(current)
                current = None
                break
            os.close(current)
            current = child
        yield current
    finally:
        if current is not None:
            os.close(current)
