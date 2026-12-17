"""Resolve the declared package graph without expanding the entire registry."""

from dataclasses import dataclass
import json
from pathlib import Path
import re

REFERENCE = re.compile(
    r"^(app|bundle|component|organization|world|world-data|desktop-data|persona|geography|dataset)://([a-zA-Z0-9._-]+)@([a-zA-Z0-9._-]+)$"
)
DESCRIPTORS = {
    "app": "worldengine.json",
    "bundle": "worldengine.json",
    "component": "worldengine.json",
    "organization": "worldengine.json",
    "world": "package.json",
    "persona": "package.json",
    "geography": "package.json",
    "world-data": "manifest.json",
    "desktop-data": "manifest.json",
    "dataset": "dataset.json",
}


def references(value):
    if isinstance(value, str):
        if REFERENCE.fullmatch(value):
            yield value
    elif isinstance(value, (list, tuple)):
        for row in value:
            yield from references(row)
    elif isinstance(value, dict):
        for key, row in value.items():
            if key == "exclude_refs":
                continue
            if key == "software" and isinstance(row, list):
                for package in row:
                    if isinstance(package, dict) and all(
                        k in package for k in ("kind", "package_id", "version")
                    ):
                        yield f"{package['kind']}://{package['package_id']}@{package['version']}"
            elif (
                key == "base_pack"
                and isinstance(row, str)
                and "://" not in row
                and "@" in row
            ):
                yield "desktop-data://" + row
            elif (
                key == "ref"
                or key.endswith("_ref")
                or key.endswith("_dependencies")
                or key
                in {
                    "dependencies",
                    "base_packs",
                    "extends",
                    "datasets",
                    "geography",
                    "organizations",
                    "components",
                    "persona",
                    "apps",
                }
            ):
                yield from references(row)
            elif isinstance(row, dict):
                yield from references(row)
            elif isinstance(row, (list, tuple)):
                for child in row:
                    if isinstance(child, (dict, list, tuple)):
                        yield from references(child)


@dataclass(frozen=True)
class Dependency:
    kind: str
    root: Path
    marker: Path
    relative: str
    documents: tuple


class PackageClosure:
    def __init__(self, roots):
        self.roots = tuple(dict.fromkeys(Path(root).resolve() for root in roots))
        self.catalogs = []
        self.aliases = {}
        self.loaded = {}
        for root in self.roots:
            path = root / "catalog.json"
            catalog = json.loads(path.read_text()) if path.is_file() else {}
            self.catalogs.append(
                {
                    ref: row["path"]
                    for group in catalog.values()
                    if isinstance(group, dict)
                    for ref, row in group.items()
                    if isinstance(row, dict) and isinstance(row.get("path"), str)
                }
            )

    def load(self, marker, root):
        marker = Path(marker)
        if marker in self.loaded:
            return self.loaded[marker]
        resolved = marker.resolve()
        if not resolved.is_relative_to(root) or marker.is_symlink():
            raise ValueError("Package dependency escapes its registry: " + str(marker))
        value = json.loads(marker.read_text())
        relative = marker.parent.relative_to(root).as_posix()
        kind = relative.split("/")[0]
        documents = [value]
        for key in ("app", "organization"):
            filename = value.get(key)
            if key == "app" and isinstance(value.get("app_contract"), str):
                filename = value["app_contract"]
            if isinstance(filename, str):
                path = marker.parent / filename
                if (
                    not path.resolve().is_relative_to(marker.parent.resolve())
                    or path.is_symlink()
                ):
                    raise ValueError("Package component escapes its source")
                documents.append(json.loads(path.read_text()))
        result = Dependency(kind, marker.parent, marker, relative, tuple(documents))
        self.loaded[marker] = result
        return result

    def resolve(self, reference):
        match = REFERENCE.fullmatch(reference)
        if not match:
            raise ValueError("Unsupported dependency reference: " + reference)
        kind, identity, version = match.groups()
        for root, catalog in zip(self.roots, self.catalogs, strict=True):
            paths = [catalog[reference]] if reference in catalog else []
            paths.append(
                f"dataset/source/{identity}/{version}"
                if kind == "dataset"
                else f"{kind}/{identity}/{version}"
            )
            for path in dict.fromkeys(paths):
                marker = root / path / DESCRIPTORS[kind]
                if marker.is_file():
                    result = self.load(marker, root)
                    document = result.documents[0]
                    actual = (
                        document.get("release_id")
                        if kind == "persona"
                        else document.get("revision")
                        if kind == "dataset"
                        else document.get("version")
                    )
                    if actual != version:
                        raise ValueError(
                            "Dependency revision differs from reference: " + reference
                        )
                    return result
            # App component IDs can differ from their software package IDs.
            # Index those aliases once per kind/root, loading only descriptors.
            key = (root, kind)
            if kind in {"app", "organization"}:
                if key not in self.aliases:
                    aliases = {}
                    markers = [
                        *(root / kind).glob("*/*/worldengine.json"),
                        *(root / "bundle").glob("*/*/worldengine.json"),
                    ]
                    for marker in markers:
                        package = self.load(marker, root)
                        metadata = package.documents[0]
                        for component in package.documents[1:]:
                            name = (
                                component.get("app_id")
                                if kind == "app"
                                else component.get("package_id")
                            )
                            if name:
                                alias = f"{kind}://{name}@{metadata['version']}"
                                if alias in aliases and aliases[alias] != package:
                                    raise ValueError("Ambiguous dependency: " + alias)
                                aliases[alias] = package
                    self.aliases[key] = aliases
                if reference in self.aliases[key]:
                    return self.aliases[key][reference]
        raise ValueError("Missing package dependency: " + reference)

    def collect(self, documents, *, external_kinds=()):
        task = next(
            (
                row
                for row in documents
                if isinstance(row, dict)
                and (row.get("schema_id") == "lifeworld.task-package" or "world" in row)
            ),
            {},
        )
        excluded = set(task.get("organization_selection", {}).get("exclude_refs", []))
        overridden = {
            row["ref"].split("@", 1)[0]
            for row in task.get("organizations", [])
            if isinstance(row, dict) and "ref" in row and "instance_id" not in row
        }
        pending = list(references(documents))
        seen, result = set(), {}
        while pending:
            reference = pending.pop()
            if reference.split("://", 1)[0] in external_kinds:
                continue
            if reference in seen:
                continue
            seen.add(reference)
            package = self.resolve(reference)
            identity = (package.kind, package.relative)
            if identity in result:
                continue
            result[identity] = package
            for document in package.documents:
                if package.kind == "world":
                    document = {
                        **document,
                        "organization_dependencies": [
                            ref
                            for ref in document.get("organization_dependencies", [])
                            if ref not in excluded
                            and ref.split("@", 1)[0] not in overridden
                        ],
                    }
                pending.extend(references(document))
        return sorted(result.values(), key=lambda package: package.relative)
