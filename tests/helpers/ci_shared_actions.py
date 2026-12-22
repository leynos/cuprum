"""Shared-action pin predicates for the workflow contracts.

A Dependabot bump moves the shared-action SHA, so most contracts assert only
the shape of a pinned reference. The coverage action additionally requires a
reviewed revision: its pin must appear in
``GENERATE_COVERAGE_GUARDED_REVISIONS``, because a revision before that list's
guard can publish a pull request's baseline. Keeping the predicates beside the
runner manifests, rather than inside ``ci_runners``, keeps that module within
its line limit.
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


#: Revisions of the shared coverage action reviewed as including the
#: baseline-publication guard, oldest first. A Dependabot bump must append its
#: new SHA after confirming the guard still publishes a pull request baseline
#: only from ``refs/heads/main``.
GENERATE_COVERAGE_GUARDED_REVISIONS: typ.Final = (
    "a5765019912a8ab6882b12db049c7cde635f3a85",
    "a9e83dc3b9692e13912aeef001968007f99d232f",
)


def uses_shared_action(uses: object, action: str) -> bool:
    """Report whether ``uses`` pins a shared action to a full commit SHA.

    Returns
    -------
    bool
        ``True`` for
        ``leynos/shared-actions/.github/actions/<action>@<40 hex>``.
    """
    return pins_action(uses, f"{SHARED_ACTIONS_PREFIX}{action}")


def assert_generate_coverage_guarded_pin(uses: object, action: str) -> None:
    """Assert a coverage-action pin is a reviewed, guarded revision.

    Parameters
    ----------
    uses : object
        The workflow step's ``uses`` value.
    action : str
        The bare coverage action name.

    Raises
    ------
    TypeError
        If ``uses`` is not a string.
    AssertionError
        If ``uses`` is not a full-SHA pin of ``action``, or the revision is not
        in ``GENERATE_COVERAGE_GUARDED_REVISIONS``.
    """
    if not isinstance(uses, str):
        message = "the coverage step must name a string action"
        raise TypeError(message)
    if not uses_shared_action(uses, action):
        message = f"the coverage step must pin {action} to a full commit SHA"
        raise AssertionError(message)
    revision = uses.rsplit("@", 1)[-1]
    if revision not in GENERATE_COVERAGE_GUARDED_REVISIONS:
        message = (
            f"{action} is pinned at unreviewed revision {revision}; append it "
            "to GENERATE_COVERAGE_GUARDED_REVISIONS after confirming the "
            "baseline-publication guard"
        )
        raise AssertionError(message)
