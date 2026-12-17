"""Portable source loading and archive handling for trusted Python packages."""

from __future__ import annotations

import hashlib
import builtins
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import importlib.resources
from functools import wraps
import json
import sys
import types
import zipfile
from pathlib import Path


def _local_import_name(name, namespace, source):
    if (
        not isinstance(name, str)
        or name.startswith(".")
        or name.startswith(namespace + ".")
    ):
        return name
    top = name.split(".", 1)[0]
    if (source / top).is_dir() or any(
        (source / (top + suffix)).is_file()
        for suffix in importlib.machinery.all_suffixes()
    ):
        return namespace + "." + name
    return name


def _scoped_uuid():
    """Keep ordinary UUID objects while construction uses the World's ID scope."""
    import uuid
    from lifeworld.core.identifiers import new_identifier

    facade = types.ModuleType("uuid")
    facade.__dict__.update(vars(uuid))
    facade.uuid4 = lambda: uuid.UUID(hex=new_identifier(), version=4)
    return facade


def _scoped_importlib(namespace, source):
    """Preserve standard dynamic imports without sharing package revisions.

    Only this installed project's modules receive the facade. Global importlib
    and other worlds keep their ordinary interpreter-wide module bindings.
    """
    facade = types.ModuleType("importlib")
    facade.__dict__.update(vars(importlib))
    resources = types.ModuleType("importlib.resources")
    resources.__dict__.update(vars(importlib.resources))

    def import_module(name, package=None):
        if name == "uuid" and _local_import_name(name, namespace, source) == name:
            return _scoped_uuid()
        return importlib.import_module(
            _local_import_name(name, namespace, source),
            _local_import_name(package, namespace, source),
        )

    def resource_function(function):
        @wraps(function)
        def call(*args, **kwargs):
            if args:
                args = (_local_import_name(args[0], namespace, source), *args[1:])
            else:
                kwargs = {
                    key: _local_import_name(value, namespace, source)
                    if key in {"package", "anchor"}
                    else value
                    for key, value in kwargs.items()
                }
            return function(*args, **kwargs)

        return call

    for name in (
        "files",
        "contents",
        "is_resource",
        "open_binary",
        "open_text",
        "read_binary",
        "read_text",
        "path",
    ):
        if hasattr(importlib.resources, name):
            setattr(
                resources, name, resource_function(getattr(importlib.resources, name))
            )
    facade.import_module = import_module
    facade.resources = resources
    return facade


class _PackageLoader(importlib.machinery.SourceFileLoader):
    def __init__(self, fullname, path, namespace, source):
        super().__init__(fullname, str(path))
        self.namespace, self.source = namespace, source
        self.importlib = _scoped_importlib(namespace, source)

    def set_data(self, path, data, *, _mode=0o666):
        # Installed projects are sealed content artifacts. Importing a plugin
        # must never mutate its source tree or invalidate the Harbor digest.
        return None

    def exec_module(self, module):
        ordinary_import = builtins.__import__

        def package_import(name, globals=None, locals=None, fromlist=(), level=0):
            if not level and (name == "importlib" or name.startswith("importlib.")):
                ordinary = ordinary_import(name, globals, locals, fromlist, 0)
                for key, value in vars(importlib).items():
                    if key not in {"import_module", "resources"}:
                        setattr(self.importlib, key, value)
                if name == "importlib.resources" and fromlist:
                    return self.importlib.resources
                return (
                    self.importlib if name == "importlib" or not fromlist else ordinary
                )
            scoped = (
                _local_import_name(name, self.namespace, self.source)
                if not level
                else name
            )
            if scoped != name:
                imported = ordinary_import(scoped, globals, locals, fromlist, 0)
                return (
                    imported
                    if fromlist
                    else sys.modules[self.namespace + "." + name.split(".", 1)[0]]
                )
            if not level and name == "uuid":
                return _scoped_uuid()
            return ordinary_import(name, globals, locals, fromlist, level)

        module.__builtins__ = {**vars(builtins), "__import__": package_import}
        super().exec_module(module)


class _PackageFinder(importlib.abc.MetaPathFinder):
    def __init__(self, namespace, source):
        self.namespace, self.source = namespace, source

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(self.namespace + "."):
            return None
        location = self.source.joinpath(*fullname[len(self.namespace) + 1 :].split("."))
        package = location / "__init__.py"
        module = location.with_suffix(".py")
        source = package if package.is_file() else module
        if not source.is_file():
            return None
        loader = _PackageLoader(fullname, source, self.namespace, self.source)
        return importlib.util.spec_from_file_location(
            fullname,
            source,
            loader=loader,
            submodule_search_locations=[str(location)] if package.is_file() else None,
        )


class PackageBuildError(ValueError):
    def __init__(self, message: str, *, stage: str = "validation"):
        self.stage = stage
        super().__init__(message)


def validate_source_tree(root: Path) -> None:
    """Reject links and special files before copying any author-owned bytes."""
    import stat

    for path in (root, *root.rglob("*")):
        mode = path.lstat().st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise PackageBuildError(
                f"Software sources require regular files and directories, without symlinks: {path}",
                stage="source",
            )


def directory_digest(root: Path) -> str:
    validate_source_tree(root)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        relative = path.relative_to(root).as_posix().encode()
        content = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big") + relative)
        digest.update(len(content).to_bytes(8, "big") + content)
    return "sha256:" + digest.hexdigest()


def python_runtime_root(root: str | Path) -> Path:
    """Resolve a source tree or the current, platform-compatible wheel lock."""
    root = Path(root).resolve()
    lock_path = root / "python.lock.json"
    source = root / "src"
    if lock_path.is_file():
        lock = json.loads(lock_path.read_text())
        from lifeworld.core.events import ENGINE_VERSION
        from lifeworld.package_runtime.environment import runtime_environment

        if type(lock) is not dict or set(lock) != {
            "engine_version",
            "python",
            "runtime_root",
            "wheels",
            "runtime_environment",
            "installed_digest",
        }:
            raise PackageBuildError(
                "Python runtime lock must use the current complete contract",
                stage="import",
            )
        if (
            lock["engine_version"] != ENGINE_VERSION
            or lock["runtime_environment"] != runtime_environment()
        ):
            raise PackageBuildError(
                "Python runtime environment differs from the locked Engine/SDK; rebuild the package",
                stage="import",
            )
        runtime_root = lock.get("runtime_root")
        if runtime_root != "python":
            raise PackageBuildError(
                "Compiled Python package requires runtime_root=python"
            )
        source = root / runtime_root
        from packaging.tags import sys_tags
        from packaging.utils import InvalidWheelFilename, parse_wheel_filename

        compatible = set(sys_tags())
        if type(lock["wheels"]) is not list or not lock["wheels"]:
            raise PackageBuildError(
                "Python runtime requires a nonempty wheel lock", stage="import"
            )
        names = set()
        for wheel in lock["wheels"]:
            if (
                type(wheel) is not dict
                or set(wheel) != {"filename", "sha256"}
                or type(wheel["filename"]) is not str
                or Path(wheel["filename"]).name != wheel["filename"]
                or wheel["filename"] in names
                or type(wheel["sha256"]) is not str
                or len(wheel["sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in wheel["sha256"])
            ):
                raise PackageBuildError(
                    "Invalid Python wheel lock identity", stage="import"
                )
            names.add(wheel["filename"])
            try:
                _, _, _, tags = parse_wheel_filename(wheel["filename"])
            except InvalidWheelFilename as error:
                raise PackageBuildError(
                    "Compiled Python package has an invalid wheel identity",
                    stage="import",
                ) from error
            if not compatible.intersection(tags):
                raise PackageBuildError(
                    f"Compiled wheel {wheel['filename']} is incompatible with "
                    f"Engine Python {sys.version.split()[0]}; rebuild the package "
                    "with the deployed Engine runtime",
                    stage="import",
                )
        if lock["python"] != sys.version.split()[0]:
            raise PackageBuildError(
                "Python version differs from the locked runtime; rebuild the package",
                stage="import",
            )
        if directory_digest(source) != lock["installed_digest"]:
            raise PackageBuildError(
                "Installed Python content differs from its runtime lock", stage="import"
            )
    if not source.is_dir():
        raise PackageBuildError(f"Python package requires src/: {root}")
    return source


def load_entrypoint(root: str | Path, entrypoint: str):
    """Load trusted fixtures and application code under a source namespace.

    Formal business plugins use package_runtime.plugin.load_plugin instead.
    """
    root = Path(root).resolve()
    module, separator, attribute = entrypoint.partition(":")
    if (
        not separator
        or not attribute
        or not all(part.isidentifier() for part in module.split("."))
    ):
        raise PackageBuildError(f"Invalid Python entrypoint: {entrypoint!r}")
    source = python_runtime_root(root)
    identity = hashlib.sha256(
        (str(root) + directory_digest(source)).encode()
    ).hexdigest()[:24]
    namespace = "_worldengine_package_" + identity
    if namespace not in sys.modules:
        package = types.ModuleType(namespace)
        package.__path__ = [str(source)]
        package.__package__ = namespace
        sys.modules[namespace] = package
        sys.meta_path.insert(0, _PackageFinder(namespace, source))
    loaded = importlib.import_module(namespace + "." + module)
    result = getattr(loaded, attribute, None)
    if not callable(result):
        raise PackageBuildError(
            f"Python entrypoint is not callable: {entrypoint}", stage="import"
        )
    return result


MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_EXPANDED_BYTES = 1024 * 1024 * 1024


def unpack_source(source: Path, destination: Path) -> Path:
    if source.is_dir():
        validate_source_tree(source)
        return source.resolve()
    if (
        not source.is_file()
        or source.stat().st_size > MAX_ARCHIVE_BYTES
        or not zipfile.is_zipfile(source)
    ):
        raise PackageBuildError(
            "Source must be a Python project directory or ZIP archive"
        )
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(source) as archive:
        import stat

        members = archive.infolist()
        if (
            len(members) > 20000
            or sum(x.file_size for x in members) > MAX_EXPANDED_BYTES
        ):
            raise PackageBuildError("Expanded software exceeds its archive budget")
        seen = set()
        for member in members:
            target = (destination / member.filename).resolve()
            if (
                not target.is_relative_to(destination.resolve())
                or ".." in Path(member.filename).parts
                or "\\" in member.filename
                or member.filename.startswith("/")
                or stat.S_IFMT(member.external_attr >> 16) == stat.S_IFLNK
                or target in seen
            ):
                raise PackageBuildError(
                    f"Unsafe or duplicate archive member: {member.filename}"
                )
            seen.add(target)
        archive.extractall(destination)
    candidates = (
        [destination]
        if (destination / "worldengine.json").is_file()
        else [
            p
            for p in destination.iterdir()
            if p.is_dir() and (p / "worldengine.json").is_file()
        ]
    )
    if len(candidates) != 1:
        raise PackageBuildError(
            "ZIP must contain exactly one project with worldengine.json"
        )
    return candidates[0]


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
