"""Bounded multipart SDK messages preserve values and reject corrupt framing."""

import io
import json
import struct

import pytest

from lifeworld.package_runtime import protocol
from worldengine_sdk import Record


HEADER = struct.Struct("!III")


class Channel:
    def __init__(self, raw=b""):
        self.input = io.BytesIO(raw)
        self.output = io.BytesIO()
        self.timeouts = []

    def sendall(self, raw):
        self.output.write(raw)

    def recv(self, size):
        # Exercise partial socket reads independently of frame boundaries.
        return self.input.read(min(size, 7))

    def settimeout(self, seconds):
        self.timeouts.append(seconds)


@pytest.fixture
def small_limits(monkeypatch):
    monkeypatch.setattr(protocol, "MAX_FRAME", 32)
    monkeypatch.setattr(protocol, "MAX_MESSAGE", 128)


def wire(value):
    channel = Channel()
    protocol.send(channel, value)
    return channel.output.getvalue()


@pytest.mark.parametrize("length", [0, 1, 19, 20, 21, 51, 52, 53, 115])
def test_roundtrip_frame_boundaries_and_following_message(small_limits, length):
    value = "x" * length
    data = wire(value)
    receiver = Channel(data + wire({"next": True}))
    assert protocol.receive(receiver) == value
    assert protocol.receive(receiver) == {"next": True}
    assert receiver.input.read() == b""
    offset, index = 0, 0
    while offset < len(data):
        total, ordinal, size = HEADER.unpack(data[offset : offset + HEADER.size])
        assert ordinal == index
        assert 0 < size <= protocol.MAX_FRAME
        assert total <= protocol.MAX_MESSAGE
        offset += HEADER.size + size
        index += 1
    assert index <= 4


def test_typed_sdk_values_survive_multiple_frames(monkeypatch):
    monkeypatch.setattr(protocol, "MAX_FRAME", 128)
    monkeypatch.setattr(protocol, "MAX_MESSAGE", 512)
    value = {"kind": "return", "value": [Record("k", {"body": "正文\u0085" * 4}, 2)]}
    assert protocol.receive(Channel(wire(value))) == value


def test_oversized_send_emits_no_header_or_body(small_limits):
    channel = Channel()
    with pytest.raises(protocol.ProtocolLimitError, match=r"bytes=.*limit=128"):
        protocol.send(channel, "x" * 129)
    assert channel.output.getvalue() == b""


@pytest.mark.parametrize(
    "raw,error",
    [
        (HEADER.pack(129, 0, 32), protocol.ProtocolLimitError),
        (HEADER.pack(100, 0, 33), protocol.ProtocolLimitError),
        (HEADER.pack(0, 0, 0), protocol.ProtocolError),
        (HEADER.pack(10, 0, 0), protocol.ProtocolError),
        (HEADER.pack(10, 1, 10), protocol.ProtocolError),
        (HEADER.pack(40, 0, 20), protocol.ProtocolError),
        (
            HEADER.pack(40, 0, 32) + b"x" * 32 + HEADER.pack(41, 1, 9),
            protocol.ProtocolError,
        ),
        (
            HEADER.pack(40, 0, 32) + b"x" * 32 + HEADER.pack(40, 0, 8),
            protocol.ProtocolError,
        ),
        (
            HEADER.pack(40, 0, 32) + b"x" * 32 + HEADER.pack(40, 2, 8),
            protocol.ProtocolError,
        ),
        (
            HEADER.pack(40, 0, 32) + b"x" * 32 + HEADER.pack(40, 1, 9),
            protocol.ProtocolError,
        ),
        (HEADER.pack(40, 0, 32) + b"x" * 32, EOFError),
        (HEADER.pack(10, 0, 10) + b"x" * 9, EOFError),
        (HEADER.pack(10, 0, 10)[:8], EOFError),
    ],
)
def test_invalid_frames_fail_closed(small_limits, raw, error):
    with pytest.raises(error):
        protocol.receive(Channel(raw))


def test_corrupt_encoded_payload_is_not_accepted(small_limits):
    raw = json.dumps(["executable", "anything"]).encode()
    channel = Channel(HEADER.pack(len(raw), 0, len(raw)) + raw)
    with pytest.raises(protocol.ProtocolError, match="Unknown or malformed"):
        protocol.receive(channel)


@pytest.mark.parametrize("operation", ["send", "receive"])
def test_chunks_share_one_deadline(small_limits, monkeypatch, operation):
    value = "x" * 80
    channel = Channel(wire(value))
    moments = iter([10.0, 10.4, 11.1])
    monkeypatch.setattr(protocol.time, "monotonic", lambda: next(moments))
    with pytest.raises(TimeoutError, match="transport time budget"):
        if operation == "send":
            protocol.send(channel, value, deadline=11.0)
        else:
            protocol.receive(channel, deadline=11.0)
    assert channel.timeouts == pytest.approx([1.0, 0.6])


def test_expired_send_budget_emits_no_bytes(small_limits, monkeypatch):
    monkeypatch.setattr(protocol.time, "monotonic", lambda: 12.0)
    channel = Channel()
    with pytest.raises(TimeoutError):
        protocol.send(channel, "value", deadline=11.0)
    assert not channel.output.getvalue()
