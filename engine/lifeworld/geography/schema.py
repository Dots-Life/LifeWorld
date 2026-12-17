"""Schema helpers for immutable, offline geography bundles."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

GEOGRAPHY_SCHEMA_ID = "lifeworld.geography"
GEOGRAPHY_BUNDLE_KIND = "lifeworld.geography-bundle"
SUPPORTED_MODES = frozenset({"observed", "synthetic", "hybrid"})
TRANSPORT_MODES = frozenset({"walk", "bicycle", "ebike", "car", "van"})


class GeographyBundleError(ValueError):
    """Raised when a geography bundle violates its runtime contract."""


def _canonical_bytes(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def geography_digest(bundle: Mapping[str, Any]) -> str:
    payload = copy.deepcopy(dict(bundle))
    payload.setdefault("manifest", {}).pop("content_digest", None)
    return "sha256:" + hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def seal_geography_bundle(bundle: Mapping[str, Any]) -> dict[str, Any]:
    sealed = copy.deepcopy(dict(bundle))
    sealed.setdefault("manifest", {})["content_digest"] = geography_digest(sealed)
    validate_geography_bundle(sealed)
    return sealed


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GeographyBundleError(f"{label} must be a non-empty string")
    return value


def _reject_unknown(value: Mapping[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise GeographyBundleError(f"unknown {label} fields: {unknown}")


def _require_number(value: object, label: str, *, positive: bool = False) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise GeographyBundleError(f"{label} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise GeographyBundleError(f"{label} must be finite")
    if positive and number <= 0:
        raise GeographyBundleError(f"{label} must be positive")
    return number


def validate_geography_bundle(bundle: Mapping[str, Any]) -> None:
    if not isinstance(bundle, Mapping):
        raise GeographyBundleError("geography bundle must be an object")
    _reject_unknown(
        bundle,
        {"manifest", "map", "nodes", "links", "places", "transit", "demand"},
        "geography bundle",
    )
    manifest = bundle.get("manifest")
    if not isinstance(manifest, Mapping):
        raise GeographyBundleError("manifest must be an object")
    _reject_unknown(
        manifest,
        {
            "kind",
            "schema_id",
            "bundle_id",
            "city_id",
            "city_name",
            "mode",
            "compiler_version",
            "seed",
            "content_digest",
            "provenance",
        },
        "geography manifest",
    )
    if manifest.get("kind") != GEOGRAPHY_BUNDLE_KIND:
        raise GeographyBundleError("unsupported geography bundle kind")
    if manifest.get("schema_id") != GEOGRAPHY_SCHEMA_ID:
        raise GeographyBundleError("unsupported geography schema_id")
    if manifest.get("mode") not in SUPPORTED_MODES:
        raise GeographyBundleError(
            "manifest.mode must be observed, synthetic, or hybrid"
        )
    _require_text(manifest.get("bundle_id"), "manifest.bundle_id")
    _require_text(manifest.get("city_id"), "manifest.city_id")
    _require_text(manifest.get("city_name"), "manifest.city_name")
    _require_text(manifest.get("compiler_version"), "manifest.compiler_version")
    if not isinstance(manifest.get("seed"), int):
        raise GeographyBundleError("manifest.seed must be an integer")
    provenance = manifest.get("provenance")
    if provenance is not None:
        if not isinstance(provenance, Mapping):
            raise GeographyBundleError("manifest.provenance must be an object")
        for field in (
            "source_provider",
            "source_license",
            "snapshot_at",
            "raw_snapshot_sha256",
            "query_sha256",
        ):
            _require_text(provenance.get(field), f"manifest.provenance.{field}")
        for field in ("raw_snapshot_sha256", "query_sha256"):
            if len(str(provenance[field])) != 64:
                raise GeographyBundleError(
                    f"manifest.provenance.{field} must be a SHA256 digest"
                )

    nodes = bundle.get("nodes")
    links = bundle.get("links")
    places = bundle.get("places")
    map_data = bundle.get("map")
    if not isinstance(map_data, Mapping):
        raise GeographyBundleError("map must be an object")
    buildings = map_data.get("buildings", [])
    if not isinstance(buildings, list):
        raise GeographyBundleError("map.buildings must be an array")
    for index, building in enumerate(buildings):
        if (
            not isinstance(building, Mapping)
            or not isinstance(building.get("geometry"), list)
            or len(building["geometry"]) < 3
        ):
            raise GeographyBundleError(f"map.buildings[{index}] is invalid")
    if not isinstance(nodes, Mapping) or not nodes:
        raise GeographyBundleError("nodes must be a non-empty object")
    if not isinstance(links, Mapping) or not links:
        raise GeographyBundleError("links must be a non-empty object")
    if not isinstance(places, Mapping) or not places:
        raise GeographyBundleError("places must be a non-empty object")

    for node_id, node in nodes.items():
        _require_text(node_id, "node id")
        if not isinstance(node, Mapping):
            raise GeographyBundleError(f"node {node_id!r} must be an object")
        lat = _require_number(node.get("lat"), f"node {node_id}.lat")
        lon = _require_number(node.get("lon"), f"node {node_id}.lon")
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise GeographyBundleError(f"node {node_id!r} has invalid coordinates")

    for link_id, link in links.items():
        _require_text(link_id, "link id")
        if not isinstance(link, Mapping):
            raise GeographyBundleError(f"link {link_id!r} must be an object")
        if link.get("from_node") not in nodes or link.get("to_node") not in nodes:
            raise GeographyBundleError(f"link {link_id!r} references an unknown node")
        if type(link.get("bidirectional")) is not bool:
            raise GeographyBundleError(f"link {link_id!r} must declare bidirectional")
        if link.get("road_class") not in {"arterial", "collector", "local"}:
            raise GeographyBundleError(f"link {link_id!r} has invalid road_class")
        if "map_visible" in link and not isinstance(link["map_visible"], bool):
            raise GeographyBundleError(f"link {link_id!r} has invalid map_visible")
        _require_number(
            link.get("length_km"), f"link {link_id}.length_km", positive=True
        )
        _require_number(
            link.get("free_speed_kph"), f"link {link_id}.free_speed_kph", positive=True
        )
        _require_number(
            link.get("capacity_vph"), f"link {link_id}.capacity_vph", positive=True
        )
        modes = link.get("modes")
        if (
            not isinstance(modes, list)
            or not modes
            or not set(modes) <= TRANSPORT_MODES
        ):
            raise GeographyBundleError(f"link {link_id!r} has invalid modes")
        geometry = link.get("geometry")
        if not isinstance(geometry, list) or len(geometry) < 2:
            raise GeographyBundleError(f"link {link_id!r} has invalid geometry")
        for index, point in enumerate(geometry):
            if not isinstance(point, list) or len(point) != 2:
                raise GeographyBundleError(
                    f"link {link_id!r} geometry point {index} is invalid"
                )
            lat = _require_number(point[0], f"link {link_id}.geometry[{index}].lat")
            lon = _require_number(point[1], f"link {link_id}.geometry[{index}].lon")
            if not -90 <= lat <= 90 or not -180 <= lon <= 180:
                raise GeographyBundleError(
                    f"link {link_id!r} geometry point {index} is invalid"
                )

    for place_id, place in places.items():
        _require_text(place_id, "place id")
        if not isinstance(place, Mapping):
            raise GeographyBundleError(f"place {place_id!r} must be an object")
        _require_text(place.get("name"), f"place {place_id}.name")
        lat = _require_number(place.get("lat"), f"place {place_id}.lat")
        lon = _require_number(place.get("lon"), f"place {place_id}.lon")
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise GeographyBundleError(f"place {place_id!r} has invalid coordinates")
        access = place.get("access_nodes")
        if not isinstance(access, Mapping) or not access:
            raise GeographyBundleError(f"place {place_id!r} needs access_nodes")
        for mode, node_id in access.items():
            if mode not in TRANSPORT_MODES or node_id not in nodes:
                raise GeographyBundleError(
                    f"place {place_id!r} has invalid access node"
                )

    transit = bundle.get("transit", {})
    stops = transit.get("stops", {}) if isinstance(transit, Mapping) else None
    routes = transit.get("routes", {}) if isinstance(transit, Mapping) else None
    if not isinstance(stops, Mapping) or not isinstance(routes, Mapping):
        raise GeographyBundleError("transit.stops and transit.routes must be objects")
    for stop_id, stop in stops.items():
        if not isinstance(stop, Mapping) or stop.get("node_id") not in nodes:
            raise GeographyBundleError(
                f"transit stop {stop_id!r} references an unknown node"
            )
    for route_id, route in routes.items():
        stop_ids = route.get("stop_ids") if isinstance(route, Mapping) else None
        if (
            not isinstance(stop_ids, list)
            or len(stop_ids) < 2
            or any(stop not in stops for stop in stop_ids)
        ):
            raise GeographyBundleError(f"transit route {route_id!r} has invalid stops")
        segments = route.get("segment_minutes")
        if (
            not isinstance(segments, list)
            or len(segments) != len(stop_ids) - 1
            or any(
                _require_number(
                    value, f"transit route {route_id}.segment", positive=True
                )
                <= 0
                for value in segments
            )
        ):
            raise GeographyBundleError(
                f"transit route {route_id!r} has invalid segments"
            )
        service = route.get("service")
        if not isinstance(service, Mapping):
            raise GeographyBundleError(
                f"transit route {route_id!r} has invalid service"
            )
        start = int(service.get("start_sec", -1))
        end = int(service.get("end_sec", -1))
        headway = int(service.get("headway_sec", 0))
        if start < 0 or end <= start or headway <= 0:
            raise GeographyBundleError(
                f"transit route {route_id!r} has invalid service"
            )

    demand = bundle.get("demand")
    if not isinstance(demand, Mapping):
        raise GeographyBundleError("demand must be an object")
    profile = demand.get("hour_factors")
    if not isinstance(profile, list) or len(profile) != 24:
        raise GeographyBundleError("demand.hour_factors must contain 24 values")
    for value in profile:
        if _require_number(value, "demand.hour_factor") < 0:
            raise GeographyBundleError("demand hour factors cannot be negative")
    pairs = demand.get("od_pairs")
    if not isinstance(pairs, list):
        raise GeographyBundleError("demand.od_pairs must be a list")
    for pair in pairs:
        if (
            not isinstance(pair, Mapping)
            or pair.get("origin") not in places
            or pair.get("destination") not in places
            or _require_number(pair.get("daily_trips"), "demand.daily_trips") < 0
        ):
            raise GeographyBundleError("demand OD pair is invalid")

    expected = manifest.get("content_digest")
    if expected is not None and expected != geography_digest(bundle):
        raise GeographyBundleError("geography content digest mismatch")
