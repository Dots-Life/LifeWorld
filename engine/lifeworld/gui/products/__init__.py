"""Independent, app-owned GUI product bundles."""

from .registry import (
    ProductBundle,
    get_product_bundle,
    list_product_bundles,
    validate_product_bundles,
)

__all__ = [
    "ProductBundle",
    "get_product_bundle",
    "list_product_bundles",
    "validate_product_bundles",
]
