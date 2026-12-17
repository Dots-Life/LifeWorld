"""Lossless, content-addressed model records on the Trial's evidence disk."""

from __future__ import annotations

import json
from pathlib import Path


def write_record(path: Path, record: dict, *, durable: bool = True) -> None:
    from lifeworld.model_service.blobs import encode_event
    from lifeworld.model_service.dump import write_json

    # Cover the entire record, including repeated provider attempts and events.
    # The shared codec deduplicates large strings without changing their bytes.
    value = encode_event(path.parent, {"data": record})
    if durable:
        write_json(path, value)
    else:
        # Private intermediate conversations are removed when export exits.
        with path.open("w") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)


def read_record(path: Path) -> dict:
    from lifeworld.model_service.blobs import decode_event

    value = json.loads(path.read_text())
    if not isinstance(value, dict) or set(value) - {"data", "_evidence_blobs"}:
        raise ValueError("invalid content-addressed model record")
    result = decode_event(path.parent, value)
    if set(result) != {"data"} or not isinstance(result["data"], dict):
        raise ValueError("invalid model record payload")
    return result["data"]
