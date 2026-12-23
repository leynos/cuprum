"""Behavioural contract for the shared-action pin predicate.

``uses_shared_action`` is what every workflow contract uses to decide that a
step runs a shared action pinned to a full commit SHA. The contracts only prove
that real workflows pass it, so these cases hold the other half: what it
refuses.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.helpers.ci_shared_actions import (
    SHARED_ACTIONS_PREFIX,
    pins_action,
    uses_shared_action,
)

_SHA = "0123456789abcdef0123456789abcdef01234567"
_ACTION = "generate-coverage"


@pytest.mark.parametrize(
    "uses",
    [
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{_SHA}",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{'f' * 40}",
    ],
    ids=["mixed-digits", "all-letters"],
)
def test_a_full_sha_pin_of_the_named_action_is_accepted(uses: str) -> None:
    """Any 40-character commit SHA satisfies the shape, so a bump never fails."""
    assert uses_shared_action(uses, _ACTION)


@pytest.mark.parametrize(
    "uses",
    [
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@v1",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@main",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{_SHA[:39]}",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{_SHA}0",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{_SHA.upper()}",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{_SHA[:39]}g",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}",
        f"{SHARED_ACTIONS_PREFIX}other-action@{_SHA}",
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}-extra@{_SHA}",
        f"someone/else/.github/actions/{_ACTION}@{_SHA}",
        None,
        42,
    ],
    ids=[
        "tag",
        "branch",
        "short-sha",
        "long-sha",
        "upper-case-sha",
        "non-hex-sha",
        "unpinned",
        "other-action",
        "name-with-suffix",
        "other-owner",
        "not-a-string",
        "not-a-string-int",
    ],
)
def test_anything_but_a_full_sha_pin_of_the_named_action_is_refused(
    uses: object,
) -> None:
    """Tags, branches, short or malformed SHAs and other actions are rejected."""
    assert not uses_shared_action(uses, _ACTION)


@given(revision=st.text(alphabet="0123456789abcdef", min_size=40, max_size=40))
def test_every_forty_hex_digit_revision_is_accepted(revision: str) -> None:
    """Property: the predicate accepts any 40-digit lower-case hex revision."""
    assert uses_shared_action(f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{revision}", _ACTION)


@given(
    revision=st.text(alphabet="0123456789abcdefABCDEFgz-._/", max_size=60).filter(
        lambda text: not (len(text) == 40 and set(text) <= set("0123456789abcdef"))
    )
)
def test_no_other_revision_text_is_accepted(revision: str) -> None:
    """Property: anything that is not a 40-digit lower-case hex revision fails."""
    assert not uses_shared_action(
        f"{SHARED_ACTIONS_PREFIX}{_ACTION}@{revision}", _ACTION
    )


@pytest.mark.parametrize(
    ("action", "uses"),
    [
        ("actions/download-artifact", f"actions/download-artifact@{_SHA}"),
        ("actions/upload-artifact", f"actions/upload-artifact@{'a' * 40}"),
        ("actions/checkout", f"actions/checkout@{'0' * 40}"),
        (
            "leynos/shared-actions/.github/actions/setup-rust",
            f"{SHARED_ACTIONS_PREFIX}setup-rust@{_SHA}",
        ),
    ],
    ids=["download", "upload", "checkout", "shared-action"],
)
def test_the_generic_predicate_accepts_any_full_sha_for_its_exact_action(
    action: str, uses: str
) -> None:
    """The same shape rule serves marketplace and shared actions."""
    assert pins_action(uses, action), f"{uses} must be accepted for {action}"


@pytest.mark.parametrize(
    ("action", "uses"),
    [
        ("actions/download-artifact", "actions/download-artifact@v4"),
        ("actions/download-artifact", "actions/download-artifact@main"),
        ("actions/download-artifact", f"actions/download-artifact@{_SHA[:39]}"),
        ("actions/download-artifact", f"actions/download-artifact@{_SHA}0"),
        ("actions/download-artifact", f"actions/download-artifact@{_SHA.upper()}"),
        ("actions/download-artifact", f"actions/download-artifact@{_SHA[:39]}g"),
        ("actions/download-artifact", "actions/download-artifact"),
        ("actions/checkout", f"actions/checkout-extra@{_SHA}"),
        ("actions/download-artifact", f"actions/upload-artifact@{_SHA}"),
        ("actions/checkout", f"checkout@{_SHA}"),
        ("actions/download-artifact", None),
        ("", f"@{_SHA}"),
    ],
    ids=[
        "tag",
        "branch",
        "short-sha",
        "long-sha",
        "upper-case-sha",
        "non-hex-sha",
        "unpinned",
        "name-with-suffix",
        "different-action",
        "missing-owner",
        "not-a-string",
        "empty-action",
    ],
)
def test_the_generic_predicate_rejects_anything_but_a_full_sha_pin(
    action: str, uses: object
) -> None:
    """Tags, malformed revisions and similarly named actions are refused."""
    assert not pins_action(uses, action), f"{uses!r} must be rejected for {action}"


@given(
    action=st.from_regex(r"[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)+", fullmatch=True),
    revision=st.text(alphabet="0123456789abcdef", min_size=40, max_size=40),
)
def test_the_generic_predicate_accepts_generated_full_sha_pins(
    action: str, revision: str
) -> None:
    """Property: any generated action and 40-digit lowercase hex revision passes."""
    assert pins_action(f"{action}@{revision}", action), (
        f"{action}@{revision} must be accepted"
    )
