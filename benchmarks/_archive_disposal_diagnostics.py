"""Failure descriptions shared by archive disposal and rollback cleanup."""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth


def _durable_disposal_failure(
    destination: pth.Path,
    backup: pth.Path,
    error: Exception | None,
) -> Exception:
    """Describe a failed durable-backup removal with its destination context."""
    if error is not None:
        error.add_note(
            f"while removing settled backup {backup} for destination {destination}"
        )
        return error
    detail = f"cannot remove settled recovery backup {backup} for {destination}"
    return OSError(detail)
