"""Generated sibling basenames for benchmark artefact publication.

Backups, restore temporaries, and manifest temporaries receive random
single-component basenames so they cannot collide with planned destinations
or another writer's entries.
"""

from __future__ import annotations

import secrets
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Source of staging, payload, backup, restore, and manifest names.
#: *n* is the requested token size.
type TokenFactory = cabc.Callable[[int], str]


def _is_single_component(token: str) -> bool:
    """Return whether *token* is one non-special path component."""
    if not token or token in {".", ".."}:
        return False
    return "/" not in token


def random_sibling_name(
    suffix: str,
    *,
    token_factory: TokenFactory = secrets.token_hex,
) -> str:
    """Return one generated sibling basename with *suffix*.

    Parameters
    ----------
    suffix : str
        Suffix appended to the generated basename.
    token_factory : collections.abc.Callable[[int], str]
        Source of the random token. The default is ``secrets.token_hex``;
        tests inject a deterministic source instead of stubbing randomness.

    Returns
    -------
    str
        A single-component basename.

    Raises
    ------
    ValueError
        If *token_factory* returns a value that is not one path component.
    """
    token = token_factory(8)
    if not _is_single_component(token):
        msg = f"token_factory returned a non-component suffix: {token!r}"
        raise ValueError(msg)
    return f".cuprum-{token}{suffix}"
