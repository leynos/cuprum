"""Record contracts for the supervisor protocol.

The cases pin every record's decode type, the final message's
round trip, and the refusal of unknown, undecodable, or mistyped
fields.
"""

from __future__ import annotations

import struct

import pytest

from cuprum._supervisor_messages import final_message
from cuprum._supervisor_protocol import (
    _Exited,
    _Failure,
    _Final,
    _FrameDecoder,
    _ProtocolError,
    _Started,
    _Usage,
    decode_record,
)

_VALID_USAGE = {
    "max_rss_bytes": 1_048_576,
    "user_cpu_seconds": 0.25,
    "system_cpu_seconds": 0.5,
}


def test_the_records_decode_to_their_types() -> None:
    """Each record shape decodes to the type its consumer expects."""
    started = decode_record({"type": "started", "pid": 7})
    failure = decode_record(
        {"type": "error", "stage": "spawn", "errno": 2, "message": "missing"},
    )
    final = decode_record({
        "type": "final",
        "status": 7 << 8,
        "exit_code": 7,
        "usage": {
            "max_rss_bytes": 4096,
            "user_cpu_seconds": 0.5,
            "system_cpu_seconds": 0.25,
        },
        "survivors": [11],
        "signals_failed": [],
        "reap_failures": [12],
        "budget_expired": True,
        "escalated": False,
        "elapsed_s": 0.75,
    })

    assert isinstance(started, _Started), f"started decoded as {type(started)}"
    assert started.pid == 7, "the started record must carry the command pid"
    assert isinstance(failure, _Failure), f"error decoded as {type(failure)}"
    assert failure.stage == "spawn", "the failure must name its stage"
    assert isinstance(final, _Final), f"final decoded as {type(final)}"
    assert final.exit_code == 7, "the final record must carry the exit code"
    assert final.usage == _Usage(
        max_rss_bytes=4096,
        user_cpu_seconds=0.5,
        system_cpu_seconds=0.25,
    ), f"the usage must round-trip; got {final.usage!r}"
    assert final.survivors == (11,), "survivors must decode as a tuple"
    assert final.reap_failures == (12,), "reap failures must decode as a tuple"
    assert final.budget_expired, "the expired budget flag must survive"


def test_the_exited_record_carries_the_command_result() -> None:
    """The pre-cleanup exit record decodes with status and usage."""
    record = decode_record({
        "type": "exited",
        "status": 7 << 8,
        "exit_code": 7,
        "usage": dict(_VALID_USAGE),
    })

    assert isinstance(record, _Exited), f"exited decoded as {type(record)}"
    assert record.exit_code == 7, "the exited record must carry the exit code"
    assert record.usage is not None, "the exited record must carry usage"


def test_the_final_record_renders_back_to_the_same_message() -> None:
    """The supervisor's renderer and the host's decoder agree."""
    record = _Final(
        status=7 << 8,
        exit_code=7,
        usage=_Usage(
            max_rss_bytes=4096,
            user_cpu_seconds=0.5,
            system_cpu_seconds=0.25,
        ),
        survivors=(11,),
        signals_failed=(13,),
        reap_failures=(12,),
        budget_expired=False,
        elapsed_s=0.75,
        escalated=True,
        close_errnos=(5, 4),
    )

    message = final_message(record)

    assert decode_record(message) == record, (
        "a rendered final record must decode to the record it came from"
    )


def test_an_unknown_record_type_is_refused() -> None:
    """A record this protocol does not define is an error, not a default."""
    with pytest.raises(_ProtocolError, match="unknown control record"):
        decode_record({"type": "surprise"})


@pytest.mark.parametrize(
    "payload",
    [b"\xff", b"{"],
    ids=["invalid-ascii", "invalid-json"],
)
def test_an_undecodable_frame_is_a_protocol_error(payload: bytes) -> None:
    """Invalid ASCII or JSON is a protocol error, not an arbitrary exception."""
    decoder = _FrameDecoder()

    with pytest.raises(_ProtocolError):
        decoder.feed(struct.pack("!I", len(payload)) + payload)


@pytest.mark.parametrize(
    "usage",
    [
        {**_VALID_USAGE, "max_rss_bytes": "not-a-number"},
        {**_VALID_USAGE, "max_rss_bytes": float("inf")},
        {**_VALID_USAGE, "max_rss_bytes": True},
        {**_VALID_USAGE, "max_rss_bytes": 1.5},
        {**_VALID_USAGE, "max_rss_bytes": -1},
        {**_VALID_USAGE, "user_cpu_seconds": None},
        {**_VALID_USAGE, "user_cpu_seconds": "2"},
        {},
    ],
    ids=[
        "string",
        "infinity",
        "boolean",
        "fractional-rss",
        "negative-rss",
        "none",
        "numeric-string",
        "missing-fields",
    ],
)
def test_non_numeric_usage_is_a_protocol_error(usage: dict[str, object]) -> None:
    """A final record with non-numeric usage fails as a protocol error."""
    with pytest.raises(_ProtocolError):
        decode_record({
            "type": "final",
            "status": 0,
            "exit_code": 0,
            "usage": usage,
            "survivors": [],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "escalated": False,
            "elapsed_s": 0.0,
        })


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("close_errnos", "5"),
        ("close_errnos", ["5"]),
        ("budget_expired", "false"),
        ("budget_expired", 0),
        ("budget_expired", None),
        ("escalated", "false"),
        ("escalated", 0),
        ("escalated", None),
        ("elapsed_s", "x"),
        ("elapsed_s", [1.0]),
        ("elapsed_s", float("inf")),
        ("elapsed_s", -1.0),
        ("elapsed_s", True),
        ("elapsed_s", None),
    ],
)
def test_a_malformed_final_cleanup_metric_is_a_protocol_error(
    key: str,
    value: object,
) -> None:
    """A final record's cleanup metrics are validated as strictly as its usage."""
    record: dict[str, object] = {
        "type": "final",
        "status": 0,
        "exit_code": 0,
        "usage": dict(_VALID_USAGE),
        "survivors": [],
        "signals_failed": [],
        "reap_failures": [],
        "budget_expired": False,
        "escalated": False,
        "elapsed_s": 0.0,
    }
    record[key] = value

    with pytest.raises(_ProtocolError):
        decode_record(record)


@pytest.mark.parametrize(
    "message",
    [
        {"type": "started", "pid": True},
        {
            "type": "final",
            "status": 0,
            "exit_code": 0,
            "usage": None,
            "survivors": [True],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "escalated": False,
            "elapsed_s": 0.0,
        },
    ],
    ids=["boolean-pid", "boolean-survivor"],
)
def test_booleans_are_not_integers_in_control_records(
    message: dict[str, object],
) -> None:
    """A JSON boolean must not become a process identifier or diagnostic pid."""
    with pytest.raises(_ProtocolError):
        decode_record(message)


@pytest.mark.parametrize(
    "key",
    [
        "survivors",
        "signals_failed",
        "reap_failures",
        "budget_expired",
        "escalated",
        "elapsed_s",
    ],
)
def test_a_final_record_omitting_a_cleanup_field_is_a_protocol_error(
    key: str,
) -> None:
    """Every cleanup field is required, not defaulted.

    Defaulting an absent field to empty or false reports a supervisor that
    published no cleanup outcome as a clean one, which is the reading the whole
    path exists to avoid.
    """
    record: dict[str, object] = {
        "type": "final",
        "status": 0,
        "exit_code": 0,
        "usage": dict(_VALID_USAGE),
        "survivors": [],
        "signals_failed": [],
        "reap_failures": [],
        "budget_expired": False,
        "escalated": False,
        "elapsed_s": 0.0,
    }
    del record[key]

    with pytest.raises(_ProtocolError, match=key):
        decode_record(record)
