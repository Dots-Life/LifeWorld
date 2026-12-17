"""Pinned ordinary programs installed into the user OS before task binding."""

from .manifest import load_package, resolve_packages

__all__ = ["load_package", "resolve_packages"]
