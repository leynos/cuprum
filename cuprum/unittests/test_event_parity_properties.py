"""Generated workloads must keep the same payloads as the composed callback.

The matrix pins the payload for the finite combinations a caller chooses. This
module samples instead: arbitrary lines, chunk boundaries, hook sequences,
callback shapes, and metadata are drawn, driven through the real composed
callback via ``_consume_stream``, and compared against an oracle built from the
drawn inputs. The oracle never calls ``emit``, so the two cannot drift together.

The property extends the 5.2.2 dispatch specification (V1), whose event is
fixed, by adding the payload, modes, and generated inputs. ``hypothesis.event``
labels each example's class, and a ``hypothesis.find`` check shows every class
is reachable, so a label cannot be silently empty. A negative control runs the
same comparison with the ``env`` fault installed and requires it to fail.

The drawn ``capture`` value decides what the drain must report: the decoded
payload when capture is on, and ``None`` when it is off.
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, event, find, given, settings

from tests.helpers.event_parity import property_checks, property_inputs
from tests.helpers.event_parity.property_inputs import _Case

pytestmark = pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="byte-mode replacement characters differ by platform encoding",
)

_SETTINGS = settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@_SETTINGS
@given(case=property_inputs._case())
def test_generated_lines_reach_the_hook_with_the_drawn_payload(case: _Case) -> None:
    """Each drawn hook's line events equal the oracle, and the drawn capture holds."""
    for label in property_inputs.classify(case):
        event(label)
    run = property_checks.run_case(case)

    problems = property_checks.divergences(case, run)
    assert not problems, "\n".join(problems)


def test_each_class_the_property_labels_is_reachable() -> None:
    """Every class the property labels can be drawn, so no label is empty.

    ``hypothesis.find`` searches for one witness of each shape rather than
    trusting that an unlabelled run happened to cover it.
    """
    labels = (
        "empty-line",
        "no-trailing-newline",
        "split-inside-line",
        "split-multibyte",
        "callback-awaitable",
    )
    for label in labels:
        found = find(
            property_inputs._case(),
            lambda case, label=label: label in property_inputs.classify(case),
            settings=settings(max_examples=300, deadline=None),
        )
        assert found is not None, f"the {label!r} class was not reachable"


_NEGATIVE = _Case(
    lines=("alpha\n", "beta\n"),
    split=2,
    hooks=("sync",),
    callback="absent",
    capture=True,
    echo=False,
    cwd="/prop/workdir",
    env=(("PARITY", "prop"),),
    env_mode="replace",
    resolved_path=None,
    capture_mode="text",
    pid=1,
    program="prop-program",
    argv=(),
    project="prop-project",
)


def test_the_env_fault_is_caught_by_the_same_comparison() -> None:
    """The same comparison the property uses rejects the ``env`` fault.

    The control runs the fault through the shared comparison rather than
    checking ``env`` separately, so a comparison that stopped looking at a
    field cannot pass its control by being judged elsewhere. A clean run under
    the same comparison is asserted first, so the failure that follows is the
    fault and not a broken control.
    """
    baseline = property_checks.run_case(_NEGATIVE)
    assert not property_checks.divergences(_NEGATIVE, baseline), (
        "the control's clean run must diverge in nothing before the fault is added"
    )

    faulty = property_checks.run_case(_NEGATIVE, "env")
    problems = property_checks.divergences(_NEGATIVE, faulty)
    assert problems, "the comparison must see the env fault as a divergence"
    assert any("env" in problem for problem in problems), (
        f"the divergence must name env; it reported {problems!r}"
    )


def test_a_discarded_callback_awaitable_is_caught() -> None:
    """Dropping the awaitable the callback returns loses its deliveries.

    The callback records each delivery *after* its suspension point, so the
    only thing that makes the delivery observable is something awaiting the
    coroutine. A control that never discards it would pass whether or not the
    recording happened at all.
    """
    case = _NEGATIVE._replace(callback="awaitable")

    baseline = property_checks.run_case(case)
    assert not property_checks.divergences(case, baseline), (
        "the control's clean run must diverge in nothing before the fault is added"
    )

    faulty = property_checks.run_case(case, "callback_awaitable_discarded")
    problems = property_checks.divergences(case, faulty)
    assert problems, "dropping the callback's awaitable must be visible as a divergence"
