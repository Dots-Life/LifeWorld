import hashlib
import json

import pytest

from harbor.environments.lifeworld.model_evidence_records import (
    read_record,
    write_record,
)


def test_repeated_images_and_provider_attempts_are_stored_once(tmp_path):
    image = "data:image/png;base64," + "0123456789abcdef" * 8192
    records = []
    for i in range(20):
        record = {
            "request_id": str(i),
            "raw": {"messages": [{"image": image}] * (i + 1)},
            "provider_attempts": [{"request": {"image": image}}],
            "events": [{"data": image}],
        }
        write_record(tmp_path / f"{i}.json", record)
        records.append(record)
    assert len(list((tmp_path / "blobs").glob("*.gz"))) == 1
    assert all(
        read_record(tmp_path / f"{i}.json") == record
        for i, record in enumerate(records)
    )
    stored = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())
    expanded = sum(len(json.dumps(row).encode()) for row in records)
    assert stored < expanded / 20


def test_changed_blob_fails_integrity_check(tmp_path):
    import gzip

    value = "x" * 20000
    path = tmp_path / "record.json"
    write_record(path, {"image": value})
    (
        tmp_path / "blobs" / (hashlib.sha256(value.encode()).hexdigest() + ".gz")
    ).write_bytes(gzip.compress(b"changed"))
    with pytest.raises(ValueError, match="digest mismatch"):
        read_record(path)


def test_unrecognized_export_record_is_rejected(tmp_path):
    path = tmp_path / "record.json"
    path.write_text('{"request_id":"unsealed"}')
    with pytest.raises(ValueError, match="content-addressed"):
        read_record(path)
