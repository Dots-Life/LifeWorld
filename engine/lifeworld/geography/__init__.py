"""Versioned, offline geography assets used by the simulation runtime."""

from lifeworld.geography.compiler import extend_with_place_anchors
from lifeworld.geography.schema import (
    GEOGRAPHY_BUNDLE_KIND,
    GEOGRAPHY_SCHEMA_ID,
    GeographyBundleError,
    seal_geography_bundle,
    validate_geography_bundle,
)

__all__ = [
    "GEOGRAPHY_BUNDLE_KIND",
    "GEOGRAPHY_SCHEMA_ID",
    "GeographyBundleError",
    "extend_with_place_anchors",
    "seal_geography_bundle",
    "validate_geography_bundle",
]
