"""Software-owned private data sources, versioned with their author project."""

import json
from pathlib import Path

from .packaging import PackageBuildError, directory_digest


def sources(root, manifest):
    root = Path(root).resolve()
    declaration = manifest.get("private_data", {"datasets": []})
    if (
        not isinstance(declaration, dict)
        or set(declaration) != {"datasets"}
        or not isinstance(declaration["datasets"], list)
    ):
        raise PackageBuildError(
            "private_data requires a datasets array", stage="private-data"
        )
    paths = []
    for relative in declaration["datasets"]:
        if (
            not isinstance(relative, str)
            or not relative
            or Path(relative).is_absolute()
            or ".." in Path(relative).parts
        ):
            raise PackageBuildError(
                "Private datasets must be inside the software project",
                stage="private-data",
            )
        path = (root / relative).resolve()
        if (
            path == root
            or not path.is_relative_to(root)
            or not (path / "dataset.json").is_file()
        ):
            raise PackageBuildError(
                "Missing software private dataset: " + relative, stage="private-data"
            )
        if path in paths:
            raise PackageBuildError(
                "Repeated software private dataset", stage="private-data"
            )
        paths.append(path)
    return paths


def selected_sources(task, registry):
    from .compiler import _dependency_selections
    from .source_registry import resolve_component

    selected = _dependency_selections(task, registry)
    datasets = {}
    for kind, refs in selected.items():
        for ref in refs.values():
            identity, version = ref.split("://", 1)[1].rsplit("@", 1)
            root = resolve_component(kind, identity, version, registry)
            descriptor = root / "worldengine.json"
            if not descriptor.is_file():
                continue
            for path in sources(root, json.loads(descriptor.read_text())):
                data = json.loads((path / "dataset.json").read_text())
                key, digest = data["dataset_id"], directory_digest(path)
                if key in datasets and datasets[key][1] != digest:
                    raise PackageBuildError(
                        f"Selected software supplies conflicting private dataset {key}",
                        stage="private-data",
                    )
                datasets[key] = (path, digest)
    return [value[0] for value in datasets.values()]
