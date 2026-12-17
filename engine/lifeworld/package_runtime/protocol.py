"""Bounded JSON transport. Never deserialize executable Python objects."""

import base64
from dataclasses import fields
import json
import struct
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

from worldengine_sdk import Event, Record, Request, Response, Timer
from worldengine_sdk.datasets import DatasetPage
from worldengine_sdk.app_contracts import KernelIntent, KernelResult, AppResponse
from worldengine_sdk.async_records import PendingAction, Interrupt

MAX_FRAME = 16 * 1024 * 1024
MAX_MESSAGE = 64 * 1024 * 1024
# Every frame carries total encoded bytes, its zero-based ordinal, and its
# own length. Canonical full-size intermediate frames bound both memory and
# frame count, and make reordered/duplicated/truncated chunks fail closed.
_HEADER = struct.Struct("!III")
VALUE_TYPES = {
    t.__name__: t
    for t in (
        Event,
        Record,
        Request,
        Response,
        Timer,
        DatasetPage,
        KernelIntent,
        KernelResult,
        AppResponse,
        PendingAction,
        Interrupt,
    )
}


class ProtocolError(RuntimeError):
    pass


class ProtocolLimitError(ProtocolError):
    def __init__(self, size, limit, *, scope="message"):
        super().__init__(f"SDK {scope} exceeds size limit: bytes={size}, limit={limit}")


def _set_deadline(channel, deadline):
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Package transport time budget exhausted")
        channel.settimeout(remaining)


def encode(value):
    if value is None or type(value) in (str, int, float, bool):
        return ["scalar", value]
    if type(value) is bytes:
        return ["bytes", base64.b64encode(value).decode("ascii")]
    if type(value) is ZoneInfo:
        return ["zone", value.key]
    if type(value) is datetime:
        return ["datetime", [value.isoformat(), getattr(value.tzinfo, "key", None)]]
    if type(value) is date:
        return ["date", value.isoformat()]
    if type(value) in (list, tuple):
        return ["tuple" if type(value) is tuple else "list", [encode(v) for v in value]]
    if type(value) is dict and all(type(k) is str for k in value):
        return ["dict", {k: encode(v) for k, v in value.items()}]
    if type(value) in VALUE_TYPES.values():
        return [
            type(value).__name__,
            {f.name: encode(getattr(value, f.name)) for f in fields(value)},
        ]
    raise ProtocolError(f"Unsupported SDK value: {type(value).__name__}")


def decode(value):
    if type(value) is not list or len(value) != 2:
        raise ProtocolError("Malformed SDK value")
    kind, data = value
    if kind == "scalar" and (data is None or type(data) in (str, int, float, bool)):
        return data
    if kind == "bytes" and type(data) is str:
        return base64.b64decode(data, validate=True)
    if kind == "zone" and type(data) is str:
        return ZoneInfo(data)
    if kind == "datetime" and type(data) is list and len(data) == 2:
        result = datetime.fromisoformat(data[0])
        return result.astimezone(ZoneInfo(data[1])) if data[1] else result
    if kind == "date" and type(data) is str:
        return date.fromisoformat(data)
    if kind in ("list", "tuple") and type(data) is list:
        result = [decode(v) for v in data]
        return tuple(result) if kind == "tuple" else result
    if kind == "dict" and type(data) is dict:
        return {k: decode(v) for k, v in data.items()}
    if type(kind) is str and kind in VALUE_TYPES and type(data) is dict:
        return VALUE_TYPES[kind](**{k: decode(v) for k, v in data.items()})
    raise ProtocolError("Unknown or malformed SDK value")


def send(channel, value, *, deadline=None):
    raw = json.dumps(encode(value), allow_nan=False, separators=(",", ":")).encode()
    total = len(raw)
    # Validate the entire logical message before emitting any framing bytes.
    if total > MAX_MESSAGE:
        raise ProtocolLimitError(total, MAX_MESSAGE)
    for index, offset in enumerate(range(0, total, MAX_FRAME)):
        size = min(MAX_FRAME, total - offset)
        _set_deadline(channel, deadline)
        # Keep small control/status messages in one write, as their consumers
        # also poll nonblocking sockets between package invocations.
        channel.sendall(_HEADER.pack(total, index, size) + raw[offset : offset + size])


def receive(channel, *, deadline=None):
    def exact(size):
        result = bytearray()
        while len(result) < size:
            _set_deadline(channel, deadline)
            chunk = channel.recv(size - len(result))
            if not chunk:
                raise EOFError("Package worker closed its channel")
            result.extend(chunk)
        return bytes(result)

    raw = bytearray()
    expected_total = None
    for expected_index in range((MAX_MESSAGE + MAX_FRAME - 1) // MAX_FRAME):
        total, index, size = _HEADER.unpack(exact(_HEADER.size))
        if total > MAX_MESSAGE:
            raise ProtocolLimitError(total, MAX_MESSAGE)
        if size > MAX_FRAME:
            raise ProtocolLimitError(size, MAX_FRAME, scope="frame")
        if expected_total is None:
            expected_total = total
        if (
            total == 0
            or total != expected_total
            or index != expected_index
            or size == 0
            or size != min(MAX_FRAME, total - len(raw))
        ):
            raise ProtocolError("Invalid SDK message framing")
        raw.extend(exact(size))
        if len(raw) == total:
            _set_deadline(channel, deadline)
            return decode(json.loads(raw))
    raise ProtocolError("SDK message exceeds frame count limit")
