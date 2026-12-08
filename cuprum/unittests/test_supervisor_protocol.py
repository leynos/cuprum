"""The supervisor's wire protocol, exercised on both sides of the channel.

The host and the supervisor are separate processes, so a field that one writes
and the other cannot read is a runtime failure no type checker can see. These
tests encode with the writer and decode with the reader, including a frame split
across reads, two frames in one read, and the refusal of a declared length that
would make the host allocate without bound.

The spawn request is tested through the same payload writer the production
spawn uses, so the memfd contents and the supervisor's parser cannot drift.
"""

from __future__ import annotations

import json
import struct
from types import MappingProxyType

import pytest

from cuprum._supervisor_protocol import (
    _MAX_FRAME_BYTES,
    _Exited,
    _Failure,
    _Final,
    _FrameDecoder,
    _ProtocolError,
    _SpawnRequest,
    _Started,
    _Usage,
    decode_record,
    decode_spawn_request,
    encode_frame,
)
from cuprum._supervisor_runtime import final_message
from cuprum._supervisor_spawn import (
    _spawn_request_payload,
    _SupervisedSpawnConfig,
)


def _config() -> _SupervisedSpawnConfig:
    """Return a spawn config with an environment and working directory."""
    return _SupervisedSpawnConfig(
        argv=("/bin/echo", "hello"),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env={"CUPRUM_PROBE": "yes"},
        cwd="/cuprum/probe",
        grace=0.25,
        timeout=None,
        startup_timeout=None,
    )


def test_a_frame_round_trips_through_the_decoder() -> None:
    """One encoded record decodes to the same object."""
    decoder = _FrameDecoder()
    messages = decoder.feed(encode_frame({"type": "started", "pid": 41}))

    assert messages == [{"type": "started", "pid": 41}], (
        f"a complete frame must decode to its record; got {messages!r}"
    )


def test_a_frame_split_across_reads_decodes_once_complete() -> None:
    """A partial frame produces nothing until the missing bytes arrive."""
    frame = encode_frame({"type": "started", "pid": 41})
    decoder = _FrameDecoder()

    assert decoder.feed(frame[:3]) == [], (
        "a frame shorter than its header must not decode"
    )
    assert decoder.feed(frame[3:-1]) == [], (
        "a frame missing its last byte must not decode"
    )
    assert decoder.feed(frame[-1:]) == [{"type": "started", "pid": 41}], (
        "the completed frame must decode on the read that completes it"
    )


def test_two_frames_in_one_read_decode_in_order() -> None:
    """Coalesced records keep their arrival order."""
    decoder = _FrameDecoder()
    data = encode_frame({"type": "started", "pid": 1}) + encode_frame({
        "type": "terminate",
        "force": True,
    })

    messages = decoder.feed(data)

    assert [message["type"] for message in messages] == ["started", "terminate"], (
        f"both coalesced frames must decode in order; got {messages!r}"
    )


def test_an_oversized_frame_is_refused() -> None:
    """A declared length beyond the protocol limit is rejected before reading it."""
    decoder = _FrameDecoder()
    header = struct.pack("!I", _MAX_FRAME_BYTES + 1)

    with pytest.raises(_ProtocolError, match="exceeds the limit"):
        decoder.feed(header)


def test_the_spawn_request_round_trips() -> None:
    """The memfd payload decodes to the config the host wrote."""
    request = decode_spawn_request(_spawn_request_payload(_config()))

    assert request == _SpawnRequest(
        argv=("/bin/echo", "hello"),
        env=(("CUPRUM_PROBE", "yes"),),
        cwd="/cuprum/probe",
        grace=0.25,
    ), f"the spawn request must round-trip; got {request!r}"


def test_the_spawn_request_preserves_an_inherited_environment() -> None:
    """A missing environment stays distinguishable from an empty one."""
    config = _SupervisedSpawnConfig(
        argv=("/bin/true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=0.0,
        timeout=None,
        startup_timeout=None,
    )

    request = decode_spawn_request(_spawn_request_payload(config))

    assert request.env is None, "an inherited environment must decode as None"
    assert request.cwd is None, "an inherited working directory must decode as None"


def test_a_spawn_request_from_another_version_is_refused() -> None:
    """A payload without this protocol's version is not guessed at."""
    with pytest.raises(_ProtocolError, match="version mismatch"):
        decode_spawn_request(b'{"version": 999, "argv": ["/bin/true"]}')


@pytest.mark.parametrize("version", [True, 1.0], ids=["boolean", "float"])
def test_a_non_integer_protocol_version_is_refused(version: object) -> None:
    """JSON true and 1.0 compare equal to 1 but are not this protocol."""
    payload = json.dumps(
        {"version": version, "argv": ["/bin/true"]},
    ).encode("ascii")

    with pytest.raises(_ProtocolError, match="must be an integer"):
        decode_spawn_request(payload)


def test_a_frame_with_an_overlong_integer_is_a_protocol_error() -> None:
    """A JSON integer past the interpreter limit is a protocol error."""
    payload = b'{"type": "started", "pid": ' + b"9" * 5000 + b"}"
    frame = struct.pack("!I", len(payload)) + payload

    with pytest.raises(_ProtocolError):
        _FrameDecoder().feed(frame)


def test_encode_frame_accepts_any_mapping() -> None:
    """A read-only mapping is materialized before the JSON encoder sees it."""
    message = MappingProxyType({"type": "terminate", "force": True})

    messages = _FrameDecoder().feed(encode_frame(message))

    assert messages == [dict(message)], (
        f"a mapping proxy must encode as its entries; got {messages!r}"
    )


def test_a_spawn_request_without_argv_is_refused() -> None:
    """An empty argv cannot name a command."""
    with pytest.raises(_ProtocolError, match="non-empty argv"):
        decode_spawn_request(b'{"version": 1, "argv": []}')


@pytest.mark.parametrize(
    "grace",
    [True, float("nan"), float("inf"), 10**400],
    ids=["boolean", "nan", "infinity", "overflowing-integer"],
)
def test_a_spawn_request_with_an_invalid_grace_is_refused(
    grace: object,
) -> None:
    """A non-finite or boolean grace is a protocol error, not a window."""
    payload = json.dumps(
        {"version": 1, "argv": ["/bin/true"], "grace": grace},
    ).encode("ascii")

    with pytest.raises(_ProtocolError):
        decode_spawn_request(payload)


def test_a_negative_grace_is_clamped_to_zero() -> None:
    """A negative host value keeps the historical zero-window behaviour."""
    payload = json.dumps(
        {"version": 1, "argv": ["/bin/true"], "grace": -2.0},
    ).encode("ascii")

    assert decode_spawn_request(payload).grace == pytest.approx(0.0), (
        "a negative grace must clamp to zero"
    )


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


_VALID_USAGE = {
    "max_rss_bytes": 1_048_576,
    "user_cpu_seconds": 0.25,
    "system_cpu_seconds": 0.5,
}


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
            "elapsed_s": 0.0,
        })


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("budget_expired", "false"),
        ("budget_expired", 0),
        ("escalated", "false"),
        ("escalated", 0),
        ("elapsed_s", "x"),
        ("elapsed_s", [1.0]),
        ("elapsed_s", float("inf")),
        ("elapsed_s", -1.0),
        ("elapsed_s", True),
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
