"""Persona — a resident of the world.

A persona is a structured description of one user (identity, finances,
preferences, habits, social graph). It is the single source from which all of
that user's initial state across every system is deterministically generated,
guaranteeing cross-app consistency (MyPCBench pattern).

Personas are stored in the project's single current JSON format; this module
loads them into a dataclass.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Persona:
    persona_id: str
    name: str
    city: str
    age: int = 30
    occupation: str = ""
    income_monthly: float = 0.0
    financial: dict[str, Any] = field(default_factory=dict)
    preferences: dict[str, Any] = field(default_factory=dict)
    habits: dict[str, Any] = field(default_factory=dict)
    social_graph: list[dict[str, Any]] = field(default_factory=list)
    # Domain blocks the data generator reads to keep the world consistent with
    # the task prompt: health drives insurance underwriting, travel drives the
    # visa case, and so on. Optional, so simpler persona files still load.
    health: dict[str, Any] = field(default_factory=dict)
    family: list[dict[str, Any]] = field(default_factory=list)
    extras: dict[str, Any] = field(default_factory=dict)

    def block(self, name: str) -> dict[str, Any]:
        """A named domain block (``travel``, ``renovation``, ``business`` …)."""
        return self.extras.get(name) or {}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Persona":
        ident = d.get("identity", {})
        known = {
            "persona_id",
            "identity",
            "financial",
            "preferences",
            "habits",
            "social_graph",
            "health",
            "family",
        }
        return cls(
            persona_id=d.get("persona_id", ident.get("name", "user")),
            name=ident.get("name", d.get("name", "user")),
            city=ident.get("city", d.get("city", "hailan")),
            age=ident.get("age", 30),
            occupation=ident.get("occupation", ""),
            income_monthly=ident.get("income_monthly", 0.0),
            financial=d.get("financial", {}),
            preferences=d.get("preferences", {}),
            habits=d.get("habits", {}),
            social_graph=d.get("social_graph", []),
            health=d.get("health", {}),
            family=d.get("family", []),
            # Case-specific blocks (travel / renovation / business /
            # caregiving_for / …) stay reachable without this class having to
            # know about every case. Leading-underscore keys are annotations.
            extras={
                k: v for k, v in d.items() if k not in known and not k.startswith("_")
            },
        )

    @classmethod
    def load(cls, path: str | Path) -> "Persona":
        path = Path(path)
        if path.suffix.lower() != ".json":
            raise ValueError(f"Persona must use the current JSON format: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Persona must be a JSON object: {path}")
        return cls.from_dict(data)
