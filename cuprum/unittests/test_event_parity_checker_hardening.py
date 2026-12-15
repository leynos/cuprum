"""The checker reports malformed input instead of crashing on it.

Two defects found in review share a shape: an input the checker is supposed to
*report* instead made it misbehave. A callback delivery whose stage could not
be attributed carries ``None``, which cannot be ordered against an ``int`` stage
key, so sorting the multiset raised ``TypeError`` rather than producing a
report; and a fault installer that raised midway left its earlier patch in
place, because the block never started and ``__exit__`` never ran.

The non-finite ``at`` case is covered where it belongs: the ``at`` rule rejects
``nan`` before comparing it, and ``nan`` is the value every comparison answers
``False`` to. The seeded-fault suite already proves the ordering half fires.
"""

from __future__ import annotations

import dataclasses as dc

import pytest

from tests.helpers.event_parity import faults, mode_rules


def test_an_unattributable_delivery_is_reported_not_raised() -> None:
    """A ``None`` stage key is compared as a multiset, never sorted."""
    delivered: list[tuple[int | None, str, str]] = [
        (None, "stdout", "orphan"),
        (0, "stdout", "a-one"),
    ]
    expected: list[tuple[int | None, str, str]] = [(0, "stdout", "a-one")]

    findings = mode_rules._order_findings(delivered, expected)

    assert not findings, (
        "the per-(stage, stream) comparison must not raise or invent a finding "
        f"for a stage it never expected; got {findings!r}"
    )


def test_a_failing_installer_restores_its_earlier_patch() -> None:
    """A fault whose second patch raises leaves no patch from its first."""
    sentinel = object()
    target = _Target()

    class _TwoStep(faults._FaultInstall):
        def _install_halfway(self) -> None:
            """Patch one seam, then fail before the second."""
            self._patch(target, "value", sentinel)
            message = "second seam missing"
            raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="second seam missing"):
        _install(_TwoStep("halfway"))

    assert target.value is not sentinel, (
        "the first patch must be restored when a later one raises"
    )


def _install(install: faults._FaultInstall) -> None:
    """Enter ``install``; the caller supplies the expected exception."""
    with install:
        pytest.fail("the block must not be entered when installation raises")


@dc.dataclass
class _Target:
    """An object with one patchable attribute, standing in for a module."""

    value: object = None
