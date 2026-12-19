"""Shared descriptor and fixture helpers for benchmark publication tests.

Rollback and ownership suites need the same anchored parent descriptor and
published-file fixture. Keeping them here lets each suite focus on one
rollback responsibility without duplicating the filesystem setup.
"""

from __future__ import annotations

import os
import typing as typ
from contextlib import contextmanager

import pytest

from benchmarks._archive_fs import closing_descriptor, operations_available
from benchmarks._archive_state import _file_signature, _FileSignature

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

ANCHORED_ONLY = pytest.mark.skipif(
    not operations_available(),
    reason="anchored directory operations are unavailable",
)


@contextmanager
def parent_descriptor(directory: pth.Path) -> cabc.Generator[int, None, None]:
    """Yield a readable descriptor for *directory* and close it on exit."""
    descriptor = os.open(
        directory,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
    )
    with closing_descriptor(descriptor):
        yield descriptor


def write_a_and_signature(
    directory: pth.Path,
) -> tuple[pth.Path, _FileSignature]:
    """Create a destination, returning it with its published signature."""
    destination = directory / "a.json"
    destination.write_text("published", encoding="utf-8")
    signature = _file_signature(destination, follow_symlinks=False)
    assert signature is not None, "the fixture destination must be inspectable"
    return destination, signature
