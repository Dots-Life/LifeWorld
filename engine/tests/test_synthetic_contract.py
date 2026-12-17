"""A rebuilt static client must not retain an obsolete form schema."""

import json

import pytest

from tools.frontend.synthetic_contract import synchronize, validate


def test_contract_rebuild_replaces_stale_forms_and_preserves_product_content(tmp_path):
    config_path = tmp_path / "client/assets/config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "app_id": "parcel",
                "operations": [{"name": "obsolete"}],
                "information_html": "预约后请准备打印件。",
            }
        )
    )
    contract = {
        "app_id": "parcel",
        "operations": [
            {
                "name": "checkout",
                "input_schema": {
                    "properties": {"pickup_address": {"type": "string"}},
                    "required": ["pickup_address"],
                },
            }
        ],
    }
    (tmp_path / "app_contract.json").write_text(json.dumps(contract))
    with pytest.raises(ValueError, match="forms differ"):
        validate(tmp_path)
    synchronize(tmp_path)
    validate(tmp_path)
    result = json.loads(config_path.read_text())
    assert result["operations"] == contract["operations"]
    assert result["information_html"] == "预约后请准备打印件。"


def test_contract_sync_rejects_another_products_configuration(tmp_path):
    path = tmp_path / "client/assets/config.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"app_id":"unrelated","operations":[]}')
    (tmp_path / "app_contract.json").write_text('{"app_id":"parcel","operations":[]}')
    before = path.read_bytes()
    with pytest.raises(ValueError, match="identity differs"):
        synchronize(tmp_path)
    assert path.read_bytes() == before
