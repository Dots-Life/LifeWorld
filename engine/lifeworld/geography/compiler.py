"""Compile task-authored place anchors into a deterministic local topology."""

from __future__ import annotations

import copy
import hashlib
import math
import random
from typing import Any, Mapping

from .schema import GeographyBundleError, TRANSPORT_MODES, seal_geography_bundle


def _stream(seed: int, key: str) -> random.Random:
    digest = hashlib.sha256(f"{seed}:place-anchor:{key}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _distance_km(left: Mapping[str, float], right: Mapping[str, float]) -> float:
    lat_scale = 111.0
    lon_scale = 111.0 * math.cos(
        math.radians((float(left["lat"]) + float(right["lat"])) / 2.0)
    )
    return math.hypot(
        (float(left["lat"]) - float(right["lat"])) * lat_scale,
        (float(left["lon"]) - float(right["lon"])) * lon_scale,
    )


def extend_with_place_anchors(
    bundle: Mapping[str, Any],
    spatial_places: Mapping[str, Mapping[str, Any]],
    *,
    profile: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return a resealed bundle containing explicitly opted-in task places.

    A World Data ``places`` record opts in with ``attributes.geography``.  It
    may provide coordinates, or an ``anchor_ref`` plus a seeded distance.  Raw
    task records never get to inject road graph IDs; the compiler owns those.
    """

    compiled = copy.deepcopy(dict(bundle))
    seed = int(compiled["manifest"]["seed"])
    added: list[str] = []
    for place_id in sorted(spatial_places):
        spatial = spatial_places[place_id]
        if place_id in compiled["places"]:
            original = compiled["places"][place_id]
            if spatial.get("name") != original["name"] or any(
                spatial.get(field) is not None
                and abs(float(spatial[field]) - float(original[coordinate])) > 1e-6
                for field, coordinate in (("latitude", "lat"), ("longitude", "lon"))
            ):
                raise GeographyBundleError(
                    f"place {place_id!r} conflicts with its declared geography; rebuild the base geography"
                )
            continue
        attributes = spatial.get("attributes") or {}
        hint = attributes.get("geography")
        if hint is None:
            continue
        if not isinstance(hint, Mapping):
            raise GeographyBundleError(
                f"place {place_id!r} attributes.geography must be an object"
            )
        stream = _stream(seed, place_id)
        latitude = spatial.get("latitude")
        longitude = spatial.get("longitude")
        explicit_coordinate = latitude is not None and longitude is not None

        anchor_ref = str(hint.get("anchor_ref", "")).strip()
        if anchor_ref:
            anchor = compiled["places"].get(anchor_ref)
            if anchor is None:
                raise GeographyBundleError(
                    f"place {place_id!r} references unknown geography anchor {anchor_ref!r}"
                )
            anchor_node = str(
                anchor["access_nodes"].get("car") or anchor["access_nodes"]["walk"]
            )
        elif explicit_coordinate:
            target = {"lat": float(latitude), "lon": float(longitude)}
            anchor_node = min(
                compiled["nodes"],
                key=lambda node_id: (
                    _distance_km(target, compiled["nodes"][node_id]),
                    node_id,
                ),
            )
        else:
            raise GeographyBundleError(
                f"place {place_id!r} must declare coordinates or geography.anchor_ref"
            )

        anchor_coordinate = compiled["nodes"][anchor_node]
        if explicit_coordinate:
            coordinate = {
                "lat": round(float(latitude), 6),
                "lon": round(float(longitude), 6),
            }
        else:
            radius_km = float(
                hint.get("distance_km", stream.uniform(*profile["distance_km_range"]))
            )
            if not math.isfinite(radius_km) or radius_km <= 0:
                raise GeographyBundleError(
                    f"place {place_id!r} geography.distance_km must be finite and positive"
                )
            bearing = math.radians(
                float(hint.get("bearing_deg", stream.uniform(0.0, 360.0)))
            )
            coordinate = {
                "lat": round(
                    float(anchor_coordinate["lat"])
                    + math.cos(bearing) * radius_km / 111.0,
                    6,
                ),
                "lon": round(
                    float(anchor_coordinate["lon"])
                    + math.sin(bearing)
                    * radius_km
                    / max(
                        1.0,
                        111.0 * math.cos(math.radians(float(anchor_coordinate["lat"]))),
                    ),
                    6,
                ),
            }

        digest = hashlib.sha256(place_id.encode("utf-8")).hexdigest()[:12]
        node_id = f"anchor-node:{digest}"
        link_id = f"anchor-link:{digest}"
        modes = list(hint.get("modes") or list(profile["mode_speeds_kph"]))
        if not modes or not set(modes) <= TRANSPORT_MODES:
            raise GeographyBundleError(
                f"place {place_id!r} has invalid geography modes"
            )
        names = profile["street_names"]
        if not hint.get("road_name") and not names:
            raise GeographyBundleError(
                f"place {place_id!r} requires a road name or a declared naming vocabulary"
            )
        road_name = str(hint.get("road_name") or names[stream.randrange(len(names))])
        length_km = max(
            0.05,
            _distance_km(anchor_coordinate, coordinate)
            * profile["distance_multiplier"],
        )
        map_visible = bool(hint.get("map_visible", length_km <= 25.0))
        road_class = str(hint.get("road_class", "local"))
        if road_class not in {"arterial", "collector", "local"}:
            raise GeographyBundleError(f"place {place_id!r} has invalid road_class")
        compiled["nodes"][node_id] = coordinate
        compiled["links"][link_id] = {
            "from_node": anchor_node,
            "to_node": node_id,
            "name": road_name,
            "road_class": road_class,
            "length_km": round(length_km, 4),
            "free_speed_kph": float(
                hint.get("free_speed_kph", profile["free_speed_kph"])
            ),
            "capacity_vph": float(hint.get("capacity_vph", profile["capacity_vph"])),
            "signal_delay_min": float(
                hint.get("signal_delay_min", profile["signal_delay_min"])
            ),
            "bpr_alpha": profile["bpr_alpha"],
            "bpr_beta": profile["bpr_beta"],
            "bidirectional": hint.get("bidirectional", profile["bidirectional"]),
            "modes": modes,
            "map_visible": map_visible,
            "geometry": [
                [float(anchor_coordinate["lat"]), float(anchor_coordinate["lon"])],
                [coordinate["lat"], coordinate["lon"]],
            ],
        }
        district = str(
            hint.get("district")
            or attributes.get("district")
            or spatial.get("city")
            or compiled["manifest"]["city_name"]
        )
        aliases = [
            str(value)
            for value in (hint.get("aliases") or attributes.get("aliases") or [])
        ]
        compiled["places"][place_id] = {
            "name": str(spatial["name"]),
            "kind": str(spatial.get("kind", "place")),
            "district": district,
            "address": str(
                hint.get("address")
                or attributes.get("address")
                or profile["address_template"].format(
                    district=district, road_name=road_name
                )
            ),
            "lat": coordinate["lat"],
            "lon": coordinate["lon"],
            "access_nodes": {mode: node_id for mode in modes},
            "aliases": list(dict.fromkeys(aliases)),
        }
        if map_visible:
            bounds = compiled["map"]["bounds"]
            bounds["south"] = min(float(bounds["south"]), coordinate["lat"] - 0.002)
            bounds["north"] = max(float(bounds["north"]), coordinate["lat"] + 0.002)
            bounds["west"] = min(float(bounds["west"]), coordinate["lon"] - 0.002)
            bounds["east"] = max(float(bounds["east"]), coordinate["lon"] + 0.002)
        added.append(place_id)

    if not added:
        return copy.deepcopy(dict(bundle)), ()
    return seal_geography_bundle(compiled), tuple(added)
