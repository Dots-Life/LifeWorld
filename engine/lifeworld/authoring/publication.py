"""Explicit installation into the existing immutable offline content registry."""

from pathlib import Path
import shutil

from ..apps.package_schema import load_app_package
from ..task_package.content_packages import load_content_package_directory


def install_package(source, registry):
    source, registry = Path(source).resolve(), Path(registry).resolve()
    if (source / "app.json").is_file():
        package = load_app_package(source)
        kind, identity, version = "app", package.app_id, package.version
    else:
        package = load_content_package_directory(source)
        kind, identity, version = package.kind, package.package_id, package.version
    destination = registry / kind / identity / version
    if destination.exists():
        raise FileExistsError(
            f"published versions are immutable: {destination}; bump the package version"
        )
    if destination.is_relative_to(source):
        raise ValueError("registry must be outside the source package")
    if any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError("package cannot contain symlinks")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination)
    return {"ref": f"{kind}://{identity}@{version}", "directory": str(destination)}
