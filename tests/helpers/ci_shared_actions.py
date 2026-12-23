"""Shared-action pin predicates for the workflow contracts.

A Dependabot bump moves the shared-action SHA, so contracts assert only the
shape of a pinned reference. The guarantee that a pull request never publishes
a coverage baseline is owned and tested in ``leynos/shared-actions``, where the
publication code lives, rather than by a revision allowlist here.
"""

from __future__ import annotations

import re
import typing as typ

#: Asserted by shape, never by value: a Dependabot bump moves the SHA.
SHARED_ACTIONS_PREFIX: typ.Final = "leynos/shared-actions/.github/actions/"
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def pins_action(uses: object, action: str) -> bool:
    """Report whether ``uses`` pins ``action`` to a full commit SHA.

    Parameters
    ----------
    uses : object
        A workflow step's ``uses`` value.
    action : str
        The exact action path, such as ``actions/download-artifact``.

    Returns
    -------
    bool
        ``True`` only when ``uses`` is ``<action>@<40 lowercase hex digits>``.
        Tags, branches, abbreviated or non-hex revisions and similarly named
        actions are refused; any full commit SHA is accepted so a Dependabot
        revision update does not need a test edit.
    """
    if not isinstance(uses, str) or not action:
        return False
    prefix = f"{action}@"
    if not uses.startswith(prefix):
        return False
    return _FULL_SHA.fullmatch(uses.removeprefix(prefix)) is not None


def uses_shared_action(uses: object, action: str) -> bool:
    """Report whether ``uses`` pins a shared action to a full commit SHA.

    Returns
    -------
    bool
        ``True`` for
        ``leynos/shared-actions/.github/actions/<action>@<40 hex>``.
    """
    return pins_action(uses, f"{SHARED_ACTIONS_PREFIX}{action}")
