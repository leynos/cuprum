"""Generated input-range properties for the supervisor's record validators.

The control protocol's validators decide which records are well formed, so
their behaviour over the input range matters beyond the named edge cases.
These properties generate seconds values, integer lists, and spawn-request
graces and assert that valid values round-trip while invalid ones raise
``_ProtocolError``.

Strategies: finite floats (with a non-negative or strictly negative range as
the case requires) and small integer lists; non-finite values are exercised as
explicit examples because Hypothesis rejects NaN and infinity as generated
measurements. The default example budget is used.
"""

from __future__ import annotations

import math
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cuprum._supervisor_protocol import (
    _ProtocolError,
    decode_spawn_request,
)
from cuprum._supervisor_spawn_request import (
    _spawn_request_payload,
    _SupervisedSpawnConfig,
)
from cuprum._supervisor_validation import (
    _optional_seconds,
    _seconds_field,
    _typed_list,
)

_FINITE = st.floats(allow_nan=False, allow_infinity=False)
_NON_NEGATIVE = st.floats(
    min_value=0.0,
    allow_nan=False,
    allow_infinity=False,
)
_NEGATIVE = st.floats(
    max_value=-1e-12,
    allow_nan=False,
    allow_infinity=False,
)


@given(value=_NON_NEGATIVE)
def test_a_non_negative_seconds_value_round_trips(value: float) -> None:
    """A finite non-negative value is returned unchanged."""
    assert _seconds_field(value, "'field'") == value, (
        f"a non-negative duration must round-trip unchanged; got {value!r}"
    )


@given(value=_NEGATIVE)
def test_a_negative_seconds_value_is_refused(value: float) -> None:
    """A negative value is not a non-negative duration."""
    with pytest.raises(_ProtocolError):
        _seconds_field(value, "'field'")


@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan])
def test_a_non_finite_seconds_value_is_refused(value: float) -> None:
    """No non-finite value can be a duration."""
    with pytest.raises(_ProtocolError):
        _seconds_field(value, "'field'")


@given(value=_FINITE)
def test_a_signed_seconds_value_round_trips(value: float) -> None:
    """The signed mode accepts any finite value."""
    assert _seconds_field(value, "'field'", non_negative=False) == value, (
        f"a signed duration must round-trip unchanged; got {value!r}"
    )


@given(value=_NON_NEGATIVE)
def test_an_optional_seconds_value_round_trips(value: float) -> None:
    """A present optional field returns its value."""
    assert _optional_seconds({"field": value}, "field") == value, (
        f"a present optional duration must round-trip; got {value!r}"
    )


def test_an_absent_optional_seconds_value_is_zero() -> None:
    """An absent optional field reads as no wait."""
    assert _optional_seconds({}, "field") == pytest.approx(0.0), (
        "an absent optional duration must read as no wait"
    )


@given(values=st.lists(st.integers(), max_size=10))
def test_a_typed_integer_list_round_trips(values: list[int]) -> None:
    """A list of integers decodes to the same tuple."""
    assert _typed_list(values, "field", int) == tuple(values), (
        f"an integer list must decode to the same tuple; got {values!r}"
    )


@given(
    values=st.lists(
        st.one_of(st.booleans(), st.text(), _FINITE),
        min_size=1,
        max_size=5,
    )
)
def test_a_typed_integer_list_refuses_non_integers(values: list[object]) -> None:
    """Booleans, strings, and floats are not integers for this contract."""
    with pytest.raises(_ProtocolError):
        _typed_list(values, "field", int)


@given(
    prefix=st.lists(st.integers(), max_size=3),
    bad=st.one_of(st.booleans(), st.text(), _FINITE),
    suffix=st.lists(st.integers(), max_size=3),
)
def test_one_invalid_element_among_valid_integers_is_refused(
    prefix: list[int],
    bad: object,
    suffix: list[int],
) -> None:
    """A single bad element fails the whole list, wherever it sits.

    The case above supplies lists of *only* invalid elements, so a validator
    that stopped at the first item — or that checked nothing past position
    zero — would still raise and pass. Here valid integers surround the bad
    one, which is what makes the position matter.
    """
    values = [*prefix, bad, *suffix]

    with pytest.raises(_ProtocolError):
        _typed_list(values, "field", int)


@given(value=st.one_of(st.text(), st.integers(), st.none()))
def test_a_typed_integer_list_refuses_non_lists(value: object) -> None:
    """A field that is not a list is refused."""
    with pytest.raises(_ProtocolError):
        _typed_list(value, "field", int)


@given(grace=_FINITE)
def test_a_negative_spawn_grace_decodes_to_zero(grace: float) -> None:
    """Any finite grace keeps its value, and a negative one clamps to zero."""
    config = _SupervisedSpawnConfig(
        argv=("/bin/true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=grace,
        clock=time.monotonic,
        inherited_environment={},
    )

    request = decode_spawn_request(
        _spawn_request_payload(config, inherited_environment={})
    )

    assert request.grace == max(0.0, grace), (
        f"the spawn grace must clamp at zero; got {request.grace!r} for {grace!r}"
    )
