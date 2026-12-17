"""Data-only Persona archive inspection and exact-source installation."""

from pathlib import Path
import tempfile
import shutil

from .task_submission import unpack_task
from .submission import submission_notes
from .packaging import PackageBuildError
from ..task_package.content_packages import load_content_package_directory


# Exact shared dependencies a Persona archive may carry so the submitter's
# package directory is self-sufficient (P0-13). They are verification inputs
# only: detached before the Persona digest is computed and never published.
DEPENDENCY_DIRECTORY = ".lifeworld-dependencies"


def detach_dependencies(root, destination):
    """Move a carried dependency registry out of an unpacked Persona tree."""
    carried = Path(root) / DEPENDENCY_DIRECTORY
    if carried.is_symlink():
        raise PackageBuildError(
            "Persona dependency registry cannot be a symlink", stage="persona-input"
        )
    if not carried.is_dir():
        return None
    unexpected = [
        child.name for child in carried.iterdir() if child.name != "desktop-data"
    ]
    if unexpected:
        raise PackageBuildError(
            f"Persona archives may only carry desktop-data dependencies: {sorted(unexpected)}",
            stage="persona-input",
        )
    shutil.move(str(carried), str(destination))
    return Path(destination)


def inspect_persona(source):
    with tempfile.TemporaryDirectory(prefix="persona-inspect-") as temporary:
        root = unpack_task(
            source, Path(temporary) / "input", manifest_name="package.json"
        )
        supplied = detach_dependencies(root, Path(temporary) / "dependencies")
        package = load_content_package_directory(root)
        if package.kind != "persona":
            raise PackageBuildError(
                "人物包上传仅接受 Persona package.json", stage="persona-input"
            )
        filesystem = package.manifest.get("filesystem")
        if filesystem:
            from ..task_package.agent_filesystem import _desktop_pack
            from ..task_package.content_packages import _directory_digest

            desktop_root, _ = _desktop_pack(
                filesystem["base_pack"], supplied_root=supplied
            )
            if _directory_digest(desktop_root) != filesystem["base_pack_digest"]:
                raise PackageBuildError(
                    "Persona desktop dependency has changed or is not the selected publication",
                    stage="persona-input",
                )
        data = package.component("persona", required=True)
        manifest = package.manifest
        return dict(
            package_id=package.package_id,
            persona_id=data["persona_id"],
            version=package.version,
            release_id=manifest["release_id"],
            display_name=manifest["display_name"],
            manifest=manifest,
            persona=data,
            content_digest=package.content_digest,
            source_tree_digest="sha256:" + package.content_digest,
            ref=package.reference,
            submission=submission_notes(root)
            if (root / "SUBMISSION.md").exists()
            else None,
        )


def install_persona_sources(sources, registry):
    seen = set()
    with tempfile.TemporaryDirectory(prefix="persona-sources-") as temporary:
        for index, source in enumerate(sources):
            root = unpack_task(
                source, Path(temporary) / str(index), manifest_name="package.json"
            )
            detach_dependencies(root, Path(temporary) / f"{index}-dependencies")
            package = load_content_package_directory(root)
            if package.kind != "persona" or package.reference in seen:
                raise PackageBuildError(
                    "Persona inputs must be unique Persona archives",
                    stage="task-persona",
                )
            seen.add(package.reference)
            target = (
                Path(registry)
                / "persona"
                / package.package_id
                / package.manifest["release_id"]
            )
            if target.exists():
                if (
                    load_content_package_directory(target).content_digest
                    != package.content_digest
                ):
                    raise PackageBuildError(
                        f"Persona publication conflicts with registry: {package.reference}",
                        stage="task-persona",
                    )
            else:
                shutil.copytree(root, target)
