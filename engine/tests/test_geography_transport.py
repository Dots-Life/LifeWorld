"""GeographyBundle, traffic, transit, journey, and Maps vertical-slice tests."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from lifeworld.assembly import CANONICAL_SYSTEM_CLASSES
from lifeworld.geography import (
    GeographyBundleError,
    validate_geography_bundle,
)
from scripts.world_data.demo_city import build_demo_city_bundle
from lifeworld.kernel import CommandEnvelope
from lifeworld.worldgen import Persona


PERSONA = (
    Path(__file__).resolve().parent.parent
    / "packages"
    / "persona"
    / "wang-ning"
    / "persona-wang-ning-v1.0.0-r1"
    / "persona.json"
)


def test_demo_bundle_is_seeded_versioned_connected_and_fictional():
    first = build_demo_city_bundle(42)
    second = build_demo_city_bundle(42)
    different = build_demo_city_bundle(43)

    assert first["manifest"]["city_name"] == "海岚市"
    assert first["manifest"]["mode"] == "synthetic"
    assert first["manifest"]["content_digest"] == second["manifest"]["content_digest"]
    assert (
        first["manifest"]["content_digest"] != different["manifest"]["content_digest"]
    )
    assert first["places"]["hailan_city"]["name"] == "海岚市"
    assert all(not place_id.startswith("shanghai_") for place_id in first["places"])
    assert all(link["geometry"] for link in first["links"].values())

    tampered = deepcopy(first)
    tampered["links"]["h00"]["length_km"] += 1
    with pytest.raises(GeographyBundleError, match="digest"):
        validate_geography_bundle(tampered)


def test_geography_json_schema_tracks_the_runtime_contract():
    schema_path = (
        Path(__file__).resolve().parents[1]
        / "doc"
        / "v1.6"
        / "schemas"
        / "geography-bundle.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["properties"]["manifest"]["$ref"] == "#/$defs/manifest"
    assert (
        schema["$defs"]["manifest"]["properties"]["schema_id"]["const"]
        == "lifeworld.geography"
    )
    assert schema["$defs"]["manifest"]["properties"]["content_digest"][
        "pattern"
    ].startswith("^sha256:")
    assert set(schema["required"]) == {
        "manifest",
        "map",
        "nodes",
        "links",
        "places",
        "transit",
        "demand",
    }
