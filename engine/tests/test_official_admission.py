import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "tools/seal_official_admission.py"
spec = importlib.util.spec_from_file_location("admission", MODULE)
admission = importlib.util.module_from_spec(spec)
spec.loader.exec_module(admission)


def captures(tmp_path):
    body = b"issued business original"
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    roots = []
    for name, handle in [("left", "doc_a"), ("right", "doc_b")]:
        p = tmp_path / name
        (p / "documents/blobs").mkdir(parents=True)
        (p / "documents/blobs" / digest.removeprefix("sha256:")).write_bytes(body)
        values = {
            "file": {
                "value": handle,
                "provenance": {
                    "field": "/file/document_id",
                    "source": {
                        "kind": "package",
                        "instance_id": "issuer",
                        "record_type": "materials",
                    },
                    "resolved_where": {"business_ref": "proof-1"},
                    "matched_count": 1,
                },
            },
            "digest": {
                "value": digest,
                "provenance": {
                    "source": {
                        "kind": "files",
                        "owner_id": "person",
                        "app_id": "issuer",
                    },
                    "field": "digest",
                    "resolved_where": {"document_id": handle},
                    "matched_count": 1,
                },
            },
            "budget": {
                "value": 100,
                "provenance": {"field": "amount", "source": {"kind": "package"}},
            },
        }
        (p / "evidence.json").write_text(
            json.dumps({"record_truths": {"values": values}})
        )
        roots.append(p)
    return roots


def test_opaque_storage_ids_need_same_business_scope_and_bytes(tmp_path):
    a, b = captures(tmp_path)
    result = admission.paired_truths(a, b)
    assert result["business_truths_equivalent"]
    assert len(result["verified_storage_handles"]) == 1


@pytest.mark.parametrize("mutation", ["bytes", "owner", "business", "ordinary_truth"])
def test_pairing_does_not_hide_real_differences(tmp_path, mutation):
    a, b = captures(tmp_path)
    path = b / "evidence.json"
    data = json.loads(path.read_text())
    v = data["record_truths"]["values"]
    if mutation == "bytes":
        next((b / "documents/blobs").iterdir()).write_bytes(b"changed")
    elif mutation == "owner":
        v["digest"]["provenance"]["source"]["owner_id"] = "another-person"
    elif mutation == "business":
        v["file"]["provenance"]["resolved_where"]["business_ref"] = "other-proof"
    else:
        v["budget"]["value"] = 200
    path.write_text(json.dumps(data))
    with pytest.raises(AssertionError):
        admission.paired_truths(a, b)
