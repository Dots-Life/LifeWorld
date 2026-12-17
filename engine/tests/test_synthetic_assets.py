import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/frontend"))
from synthetic_assets import copy_client_dist, product_family


def build(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    for name in ("index.html", "assets/app.js", "assets/index.css", "assets/dining-editorial.png", "assets/unclassified.png"):
        (dist / name).write_text(name)
    return dist, tmp_path / "client"


def test_product_selection_matches_frontend_and_future_alias(tmp_path):
    assert product_family({"app_id": "dineout"}) == "dining"
    assert product_family({"app_id": "chengchuan"}) == "work"
    assert product_family({"app_id": "new-service", "operations": []}) == "service"
    module = tmp_path / "products.mjs"
    module.write_text("const dining={family:'dining'}; export const products={newRestaurant:dining}; export const genericProduct=()=>({family:'service'});")
    assert product_family({"app_id": "newRestaurant"}, products=module) == "dining"


def test_dining_keeps_artwork_and_unknown_dependencies(tmp_path):
    dist, client = build(tmp_path)
    report = copy_client_dist(dist, client, {"app_id": "dineout"})
    assert report["omitted_unrelated_dist_artwork"] == []
    assert (client / "assets/dining-editorial.png").exists()
    assert (client / "assets/unclassified.png").exists()


def test_non_dining_keeps_code_and_existing_assets(tmp_path):
    dist, client = build(tmp_path)
    report = copy_client_dist(dist, client, {"app_id": "notes"})
    assert report["omitted_unrelated_dist_artwork"] == ["assets/dining-editorial.png"]
    assert not (client / "assets/dining-editorial.png").exists()
    for name in ("index.html", "assets/app.js", "assets/index.css", "assets/unclassified.png"):
        assert (client / name).read_bytes() == (dist / name).read_bytes()
    (client / "assets/dining-editorial.png").write_text("existing source asset")
    copy_client_dist(dist, client, {"app_id": "notes"})
    assert (client / "assets/dining-editorial.png").read_text() == "existing source asset"


@pytest.mark.parametrize("name", ["../outside.png", "/outside.png", "assets/app.js", "assets/missing.png"])
def test_invalid_or_missing_asset_declaration_fails(tmp_path, name):
    dist, client = build(tmp_path)
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"schema_id": "lifeworld.synthetic-client-assets", "optional_assets": [{"path": name, "families": ["dining"]}]}))
    with pytest.raises(ValueError):
        copy_client_dist(dist, client, {"app_id": "notes"}, profile=profile)


def test_unresolvable_family_fails(tmp_path):
    with pytest.raises(ValueError, match="resolve"):
        product_family({"app_id": "anything"}, products=tmp_path / "missing.mjs")
