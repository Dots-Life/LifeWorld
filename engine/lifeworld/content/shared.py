"""Data-owned shared vocabulary and reference exports, independent of business APIs."""

from copy import deepcopy
import json
import re
from pathlib import Path
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.events import ENGINE_VERSION
from lifeworld.world_data.packs import resolve_world_data_pack, _owned_file
from lifeworld.composition.values import References

_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,127}")


def validate_catalog(value):
    if (
        type(value) is not dict
        or set(value)
        != {"schema_id", "engine_version", "namespace", "terms", "references"}
        or value["schema_id"] != "lifeworld.shared-content"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise AppPackageError(
            "Shared catalog must use the current closed content contract"
        )
    if not isinstance(value["namespace"], str) or not _KEY.fullmatch(
        value["namespace"]
    ):
        raise AppPackageError("Shared catalog namespace is invalid")
    for section in ["terms", "references"]:
        if type(value[section]) is not dict:
            raise AppPackageError("Shared catalog entries must be keyed objects")
        for key, row in value[section].items():
            required = (
                {"label", "category", "description"}
                if section == "terms"
                else {"label", "kind", "value"}
            )
            if (
                not _KEY.fullmatch(key)
                or type(row) is not dict
                or not required <= set(row)
                or set(row) - required - {"regions", "domains"}
            ):
                raise AppPackageError("Invalid shared catalog entry: " + key)
            if any(
                type(row[field]) is not str or not row[field].strip()
                for field in required
            ):
                raise AppPackageError(
                    "Shared catalog entry requires nonempty strings: " + key
                )
            for field in ["regions", "domains"]:
                if field in row and (
                    type(row[field]) is not list
                    or any(type(x) is not str or not x for x in row[field])
                ):
                    raise AppPackageError("Invalid shared entry selectors")
    if set(value["terms"]) & set(value["references"]):
        raise AppPackageError("Shared term/reference names collide")
    return deepcopy(value)


def collect_shared(base_packs, references=None):
    refs = references if references is not None else References()
    rows = []
    for item in base_packs:
        pack = resolve_world_data_pack(item["ref"])
        descriptor = pack.manifest.get("catalog")
        if descriptor is None:
            continue
        value = validate_catalog(
            json.loads(_owned_file(pack.root, descriptor["path"]).read_text())
        )
        for section in ["terms", "references"]:
            for key, row in value[section].items():
                selection = item.get("selectors", {})
                if any(
                    selection.get(field)
                    and row.get(field)
                    and not set(selection[field]) & set(row[field])
                    for field in ["regions", "domains"]
                ):
                    continue
                name = "shared." + value["namespace"] + "." + key
                kind = "term" if section == "terms" else row["kind"]
                target = (
                    value["namespace"] + "." + key
                    if section == "terms"
                    else row["value"]
                )
                refs.add(name, kind, target, owner=pack.reference)
                rows.append(
                    {
                        "reference": name,
                        "kind": kind,
                        "value": target,
                        "source": pack.reference,
                        **deepcopy(row),
                    }
                )
    return refs, rows


def content_catalog(registry_root):
    from lifeworld.world_data.packs import world_data_source, load_world_data_pack
    from lifeworld.world_data.schema import record_key

    root = Path(registry_root) / "world-data"
    packs = []
    entities = []
    shared = []
    with world_data_source(root):
        for manifest in sorted(root.glob("*/*/manifest.json")):
            pack = load_world_data_pack(manifest.parent)
            packs.append(pack.lock_dict())
            _, entries = collect_shared([{"ref": pack.reference}])
            shared.extend(entries)
            operations, _ = pack.load_operations()
            for op in operations:
                if op["collection"] not in {
                    "places",
                    "organizations",
                    "resources",
                    "capacities",
                    "products",
                    "skus",
                    "catalog_offers",
                    "institutions",
                }:
                    continue
                entities.append(
                    {
                        "source": pack.reference,
                        "collection": op["collection"],
                        "operation": op["operation"],
                        "key": record_key(op["collection"], op["data"]),
                        "record": op["data"],
                    }
                )
    return {
        "schema_id": "lifeworld.content-catalog",
        "engine_version": ENGINE_VERSION,
        "packs": packs,
        "shared": shared,
        "entities": entities,
    }
