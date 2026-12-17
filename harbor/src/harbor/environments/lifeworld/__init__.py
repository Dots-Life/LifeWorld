"""LifeWorld environment package with lazy heavy runtime imports."""

from typing import Any

__all__ = [
    "LifeWorldCuaEnvironment",
    "LifeWorldLocalEnvironment",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    from harbor.environments.lifeworld import environment

    return getattr(environment, name)
