"""Engine-only data lineage registry and frozen world build manifest."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..world_data.schema import (
    ENGINE_VERSION,
    WORLD_DATA_BUILD_MANIFEST_SCHEMA_ID,
    content_digest,
)


class WorldDataSystem(BaseSystem):
    """Keep pack lineage compact while retaining full sparse Overlay history."""

    name = "world_data"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.records: dict[str, dict[str, Any]] = {}
        self.models = {}
        self._record_origins = {}
        self.provenance_catalog: dict[str, dict[str, Any]] = {}
        self.layer_stats: dict[str, dict[str, Any]] = {}
        self.materialized_record_count = 0
        self.build_manifest: dict[str, Any] = {
            "engine_version": ENGINE_VERSION,
            "schema_id": WORLD_DATA_BUILD_MANIFEST_SCHEMA_ID,
            "status": "uninitialized",
            "layers": [],
            "record_count": 0,
        }

    def register(self) -> None:
        # No App capability is registered. This is Engine/diagnostic state, not
        # a consumer-visible database or an administrative backdoor.
        return None

    def install_models(self, models):
        from ..world_data.models import validate_models

        if self.build_manifest.get("status") == "frozen":
            raise ValueError("mechanism models cannot change after the build is frozen")
        for name, parameters in validate_models(models).items():
            if name in self.models and self.models[name] != parameters:
                raise ValueError(f"conflicting mechanism model for {name}")
            self.models[name] = parameters

    def model(self, name):
        if name not in self.models:
            raise ValueError(f"world data must declare the {name} mechanism model")
        return deepcopy(self.models[name])

    @staticmethod
    def record_ref(collection: str, key: str) -> str:
        return f"{collection}:{key}"

    def _provenance_ref(self, provenance: dict[str, Any]) -> str:
        digest = content_digest(provenance)
        self.provenance_catalog.setdefault(digest, deepcopy(provenance))
        return digest

    def observe_collection(
        self,
        *,
        layer_id: str,
        layer_kind: str,
        operation: str,
        collection: str,
        count: int,
        provenance: dict[str, Any],
    ) -> None:
        count = int(count)
        if count < 0:
            raise ValueError("world data operation count cannot be negative")
        provenance_ref = self._provenance_ref(provenance)
        stats = self.layer_stats.setdefault(
            layer_id,
            {
                "layer_kind": layer_kind,
                "operation_count": 0,
                "collections": {},
                "provenance_refs": [],
            },
        )
        if stats["layer_kind"] != layer_kind:
            raise ValueError(f"world data layer kind changed: {layer_id}")
        stats["operation_count"] += count
        collection_stats = stats["collections"].setdefault(collection, {})
        collection_stats[operation] = collection_stats.get(operation, 0) + count
        if provenance_ref not in stats["provenance_refs"]:
            stats["provenance_refs"].append(provenance_ref)
        if operation == "add":
            self.materialized_record_count += count
        elif operation == "mask":
            self.materialized_record_count -= count
        if self.materialized_record_count < 0:
            raise ValueError("world data materialized record count became negative")

    def observe_operation(
        self,
        *,
        layer_id: str,
        layer_kind: str,
        operation: str,
        collection: str,
        key: str,
        provenance: dict[str, Any],
        input_digest: str,
        result_digest: str,
        retain_record: bool = True,
    ) -> None:
        self.observe_collection(
            layer_id=layer_id,
            layer_kind=layer_kind,
            operation=operation,
            collection=collection,
            count=1,
            provenance=provenance,
        )
        if not retain_record:
            return
        provenance_ref = self._provenance_ref(provenance)
        ref = self.record_ref(collection, key)
        prior = self.records.get(ref) or {}
        revision = int(prior.get("revision", 0)) + 1
        history = list(prior.get("history") or [])
        history.append(
            {
                "revision": revision,
                "layer_id": layer_id,
                "layer_kind": layer_kind,
                "operation": operation,
                "input_digest": input_digest,
                "result_digest": result_digest,
                "provenance_ref": provenance_ref,
            }
        )
        self.records[ref] = {
            "collection": collection,
            "key": key,
            "revision": revision,
            "masked": operation == "mask",
            "result_digest": result_digest,
            "provenance_ref": provenance_ref,
            "history": history,
        }

    def finalize(self, manifest: dict[str, Any]) -> None:
        self._record_origins.clear()
        self.build_manifest = {
            **deepcopy(manifest),
            "engine_version": ENGINE_VERSION,
            "schema_id": WORLD_DATA_BUILD_MANIFEST_SCHEMA_ID,
            "status": "frozen",
            "record_count": self.materialized_record_count,
            "overlay_lineage_count": len(self.records),
            "provenance_count": len(self.provenance_catalog),
            "layer_stats": deepcopy(self.layer_stats),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "models": deepcopy(self.models),
            "records": deepcopy(self.records),
            "provenance_catalog": deepcopy(self.provenance_catalog),
            "layer_stats": deepcopy(self.layer_stats),
            "materialized_record_count": self.materialized_record_count,
            "build_manifest": deepcopy(self.build_manifest),
        }

    def restore(self, state: dict[str, Any]) -> None:
        from ..world_data.models import validate_models

        models = validate_models(state["models"])
        if self.models and models != self.models:
            raise ValueError(
                "snapshot mechanism models differ from the installed world data"
            )
        self.models = models
        self.records = deepcopy(state.get("records", {}))
        self.provenance_catalog = deepcopy(state.get("provenance_catalog", {}))
        self.layer_stats = deepcopy(state.get("layer_stats", {}))
        self.materialized_record_count = int(
            state.get("materialized_record_count", len(self.records))
        )
        self.build_manifest = deepcopy(state.get("build_manifest", {}))
