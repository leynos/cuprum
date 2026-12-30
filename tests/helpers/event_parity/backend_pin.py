"""Pin the pure-Python stream backend for the duration of one cell run.

The backend is resolved from ``CUPRUM_STREAM_BACKEND`` and cached for the
process, so a cell's behaviour would otherwise depend on the ambient
environment and on whether the optional extension happens to be installed: an
``auto`` resolution chooses Rust where the extension is present and Python
where it is not. Plan D11 says every cell runs the pure-Python pump, as the
historical trees do, so the choice is pinned here rather than left to the
environment a test happens to run under.

Kept in its own module, beside the runner rather than inside it: the pin is one
concern with its own seam and its own two cache calls, and the runner module is
already at the repository's 400-line ceiling for ``tests/helpers``.
"""

from __future__ import annotations

import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["pinned_backend"]


@contextlib.contextmanager
def pinned_backend() -> cabc.Generator[None, None, None]:
    """Pin the pure-Python stream backend for one cell, then restore the prior one.

    The seam is the parser that reads the variable, not ``os.environ``: it is
    replaced to answer ``PYTHON`` for the duration and restored on exit, and the
    resolver caches are cleared on both edges so neither the pinned choice leaks
    into a later test nor an earlier choice leaks into this cell. Nothing in the
    process environment is read or written, so the repository's rule against
    in-process environment mutation does not apply.

    Yields
    ------
    None
        Control returns to the caller with the backend pinned.
    """
    from cuprum import _backend

    # The replacement deliberately has a different signature from the
    # production parser (it ignores the environment), so a scoped ignore is the
    # honest way to say "this is a seam", as the fault installers do for theirs.
    original = _backend._read_backend_env

    def pinned() -> _backend.StreamBackend:
        """Report the pure-Python backend whatever the environment says."""
        return _backend.StreamBackend.PYTHON

    _backend._read_backend_env = pinned  # ty: ignore[invalid-assignment] - seam
    _clear_backend_caches()
    try:
        yield
    finally:
        _backend._read_backend_env = original
        _clear_backend_caches()


def _clear_backend_caches() -> None:
    """Clear the two cached backend resolutions after the seam changes."""
    from cuprum import _backend

    _backend._check_rust_available.cache_clear()
    _backend.get_stream_backend.cache_clear()
