"""Shared pieces for environments reached through a cua-server desktop.

``cua_client`` (HTTP client of the in-guest cua-server), ``shell`` (POSIX and
PowerShell command dialects) and ``detached_supervisor`` are backend-neutral;
the LifeWorld environments and the trial controller use them directly.
"""

from typing import Any

_TRUTHY = {"1", "true", "yes", "on"}


def as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUTHY


__all__ = ["as_bool"]
