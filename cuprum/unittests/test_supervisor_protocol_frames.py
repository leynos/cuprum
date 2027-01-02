"""Frame and spawn-request contracts for the supervisor protocol.

The cases encode with the writer and decode with the reader, covering
split and coalesced frames, the frame-size bound, and the spawn
request's version, argv, environment, and grace validation.
"""

from __future__ import annotations

import json
import struct
import time
from types import MappingProxyType

import pytest

from cuprum._supervisor_protocol import (
    _MAX_FRAME_BYTES,
    _FrameDecoder,
    _ProtocolError,
    _SpawnRequest,
    decode_spawn_request,
    encode_frame,
)
from cuprum._supervisor_spawn_request import (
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
        clock=time.monotonic,
        inherited_environment={},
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


def test_a_frame_at_exactly_the_limit_is_accepted() -> None:
    """The bound is inclusive: a header declaring exactly it is not refused.

    The oversized case above declares one byte more, so an off-by-one in the
    comparison would reject the largest legal frame and no case would notice.
    """
    decoder = _FrameDecoder()
    header = struct.pack("!I", _MAX_FRAME_BYTES)

    assert decoder.feed(header) == [], (
        "a header at exactly the bound must be accepted while its payload is "
        "still outstanding"
    )


def test_the_spawn_request_round_trips() -> None:
    """The memfd payload decodes to the config the host wrote."""
    request = decode_spawn_request(
        _spawn_request_payload(_config(), inherited_environment={})
    )

    assert request == _SpawnRequest(
        argv=("/bin/echo", "hello"),
        env=(("CUPRUM_PROBE", "yes"),),
        cwd="/cuprum/probe",
        grace=0.25,
    ), f"the spawn request must round-trip; got {request!r}"


@pytest.mark.parametrize("inherited", [{}, {"LC_CTYPE": "C", "OPAQUE": "\udcff"}])
def test_the_spawn_request_preserves_an_inherited_environment(
    inherited: dict[str, str],
) -> None:
    """The host supplies inherited values without consulting the supervisor."""
    config = _SupervisedSpawnConfig(
        argv=("/bin/true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=0.0,
        clock=time.monotonic,
        inherited_environment={},
    )

    request = decode_spawn_request(
        _spawn_request_payload(config, inherited_environment=inherited)
    )

    assert request.env == tuple(inherited.items()), "the host values must survive"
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
