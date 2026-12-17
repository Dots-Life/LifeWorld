"""Validate, assemble and export the exact maintained package catalog."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from copy import deepcopy
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from lifeworld.core.events import ENGINE_VERSION
from lifeworld.plugins.packaging import directory_digest
from lifeworld.task_package.content_packages import load_content_package_directory, content_package_root
from scripts.maintained_task_sources import sources_for

ROOT = content_package_root()


def read(path):
    return json.loads(Path(path).read_text())


def file_hashes(path):
    import hashlib

    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in path.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.name != "task.json"
    }


def verify():
    catalog = read(ROOT / "catalog.json")
    if (
        catalog.get("schema_id") != "lifeworld.package-catalog"
        or catalog.get("engine_version") != ENGINE_VERSION
    ):
        raise ValueError("Package catalog must use the current schema and Engine ABI")
    verified_software = {}
    for group in (
        "tasks",
        "geography",
        "software",
        "personas",
        "worlds",
        "workspaces",
        "world_data",
        "datasets",
        "desktop_data",
    ):
        for row in catalog[group].values():
            path = (ROOT / row["path"]).resolve()
            if not path.is_relative_to(ROOT.resolve()):
                raise ValueError("Package path escapes root")
            expected = row.get("source_digest") or "sha256:" + row["content_digest"]
            if directory_digest(path) != expected:
                raise ValueError("Package digest mismatch: " + row["path"])
            if group == "software":
                metadata = read(path / "worldengine.json")
                key = (metadata["package_id"], metadata["kind"], metadata["version"])
                if key in verified_software:
                    raise ValueError("Ambiguous maintained software: " + str(key))
                verified_software[key] = (metadata["release_id"], expected)

    for reference, row in catalog["personas"].items():
        load_content_package_directory(ROOT / row["path"], reference=reference)
    # All source bytes were checked above. Validate each exact Task lock against
    # that same verified snapshot instead of hashing a shared client dozens of
    # times; assembly still rechecks its actual selected sources.
    for row in catalog["tasks"].values():
        task = read(ROOT / row["path"] / "task.json")
        for selected in task["software"]:
            key = (selected["package_id"], selected["kind"], selected["version"])
            if verified_software.get(key) != (selected["release_id"], selected["source_digest"]):
                raise ValueError("Task source lock differs from maintained software: " + str(key))
    for a, b in catalog["pairs"]:
        paths = [ROOT / catalog["tasks"][name]["path"] for name in (a, b)]
        left, right = [read(p / "task.json") for p in paths]
        # Identities and client selections may differ; business inputs and verifier must match.
        right = deepcopy(right)
        for key in ("task_id", "release_id"):
            right[key] = left[key]
        for x, y in zip(left["apps"], right["apps"], strict=True):
            y["ref"] = x["ref"]
        for x, y in zip(left["software"], right["software"], strict=True):
            if x["kind"] == "app" and x["package_id"] == y["package_id"]:
                first, second = [
                    ROOT / "app" / row["package_id"] / row["version"] for row in (x, y)
                ]
                if file_hashes(first / "src") != file_hashes(second / "src"):
                    raise ValueError("Backend mismatch: " + x["package_id"])
                contracts = [read(p / "app_contract.json") for p in (first, second)]
                for c in contracts:
                    c.pop("client", None)
                    c.pop("assets", None)
                if contracts[0] != contracts[1]:
                    raise ValueError("Business contract mismatch: " + x["package_id"])
                y.clear()
                y.update(x)
        if left != right or file_hashes(paths[0]) != file_hashes(paths[1]):
            raise ValueError("Paired task business drift: " + a)
    return catalog


def assemble(names, output, *, python_cache_root=None):
    from lifeworld.plugins.task_submission import (
        check_task_artifact,
        compile_task_submission,
    )

    catalog = verify()
    personas = tuple(ROOT / r["path"] for r in catalog["personas"].values())
    for name in names or catalog["tasks"]:
        source = ROOT / catalog["tasks"][name]["path"]
        target = output / name
        report = compile_task_submission(
            source,
            target,
            software_sources=sources_for(source, package_root=ROOT),
            persona_sources=personas,
            python_cache_root=python_cache_root,
        )
        check_task_artifact(target, report["artifact_digest"])
        print(
            json.dumps(
                {
                    "task": name,
                    "status": report["status"],
                    "artifact_digest": report["artifact_digest"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )


def export(output):
    catalog = verify()
    for kind in ("tasks", "geography", "software", "personas"):
        for row in catalog[kind].values():
            source = ROOT / row["path"]
            metadata = read(
                source
                / (
                    "worldengine.json"
                    if kind == "software"
                    else "package.json"
                    if kind == "geography"
                    else "task.json"
                    if kind == "tasks"
                    else "package.json"
                )
            )
            name = (
                f"{metadata['package_id']}@{metadata['version']}"
                if kind == "geography"
                else metadata["release_id"]
            )
            target = output / kind / (name + ".zip")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
                for p in sorted(source.rglob("*")):
                    if p.is_file() and "__pycache__" not in p.parts:
                        archive.write(p, str(p.relative_to(source)))


def main():
    global ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["verify", "assemble", "export"])
    parser.add_argument("--task", action="append")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--python-cache-root", type=Path)
    parser.add_argument("--package-root", type=Path, default=content_package_root(),
                        help="Exact batch registry (for example packages/mosaic-v1)")
    args = parser.parse_args()
    ROOT = args.package_root.resolve()
    import os
    os.environ["LIFEWORLD_CONTENT_PACKAGE_ROOT"] = str(ROOT)
    if args.action == "verify":
        catalog = verify()
        print(
            json.dumps(
                {
                    key: len(catalog[key])
                    for key in ("tasks", "software", "personas", "datasets")
                },
                ensure_ascii=False,
            )
        )
    elif args.output is None:
        parser.error("--output is required")
    elif args.action == "assemble":
        assemble(
            args.task, args.output.resolve(), python_cache_root=args.python_cache_root
        )
    else:
        export(args.output.resolve())


if __name__ == "__main__":
    main()
