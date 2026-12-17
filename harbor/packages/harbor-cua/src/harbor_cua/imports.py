from __future__ import annotations

import importlib
from typing import Any


def import_object(import_path: str) -> Any:
    """Load one explicit ``module:attribute`` reference."""
    module_name, separator, attribute_path = import_path.partition(":")
    if not separator or not module_name or not attribute_path:
        raise ValueError(
            f"Invalid import path {import_path!r}; expected 'module:attribute'"
        )
    value: Any = importlib.import_module(module_name)
    for attribute in attribute_path.split("."):
        value = getattr(value, attribute)
    return value
