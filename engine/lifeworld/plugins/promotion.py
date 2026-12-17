"""Promote one compiled source revision with an isolated, local Git commit.

The uploaded project is the authoritative source. Package release directories
may advance through several Git commits; previously built worlds keep their
immutable artifacts. Git provenance is separate from the package's own files.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import zipfile

from lifeworld.core.events import ENGINE_VERSION

from .manifest import load_manifest
from .packaging import PackageBuildError, unpack_source, write_json


class PromotionError(PackageBuildError):
    def __init__(self, message):
        super().__init__(message, stage="promotion")


def _git(repository, *arguments, env=None, input=None, raw=False):
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        input=input,
        text=True,
        capture_output=True,
        env={**os.environ, **(env or {})},
        timeout=120,
    )
    if result.returncode:
        raise PromotionError(f"Git {' '.join(arguments[:2])}: {result.stderr.strip()}")
    return result.stdout if raw else result.stdout.strip()


def _pathspecs(paths):
    return [":(literal)" + path for path in paths]


def _tree_digest(root, *, ignored_paths=frozenset()):
    entries = []
    for path in sorted(root.rglob("*")):
        if path.relative_to(root).as_posix() in ignored_paths:
            continue
        if path.is_symlink():
            raise PromotionError("Source projects cannot contain symbolic links")
        if path.is_file():
            entries.append(
                [
                    path.relative_to(root).as_posix(),
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    bool(path.stat().st_mode & 0o111),
                ]
            )
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
    )


_BYTECODE_CACHE = re.compile(r".+\.cpython-[0-9]{2,3}(?:\.opt-[0-9]+)?\.pyc")
_PYTEST_CACHE_FILES = {
    ".gitignore",
    "CACHEDIR.TAG",
    "README.md",
    "v/cache/nodeids",
    "v/cache/lastfailed",
    "v/cache/stepwise",
}


def _generated_cache_file(path: Path, relative: Path) -> bool:
    """Recognize reserved tool outputs, never an arbitrary ignored author file."""
    if path.is_symlink() or not path.is_file():
        return False
    parts = relative.parts
    if (
        len(parts) >= 2
        and parts[-2] == "__pycache__"
        and _BYTECODE_CACHE.fullmatch(parts[-1])
    ):
        # PEP 3147 filename plus a bytecode header; do not exempt a text file
        # merely renamed to look like a cache. Never import or execute it.
        with path.open("rb") as stream:
            header = stream.read(17)
        return (
            len(header) == 17
            and header[2:4] == b"\r\n"
            and header[16] in {ord("c"), ord("c") | 0x80}
        )
    for index, part in enumerate(parts):
        suffix = "/".join(parts[index + 1 :])
        if part == ".pytest_cache" and suffix in _PYTEST_CACHE_FILES:
            return True
        if part == ".ruff_cache" and (
            suffix in {".gitignore", "CACHEDIR.TAG"}
            or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+/[0-9]+", suffix)
        ):
            return True
    return False


def _working_tree_changes(
    repository: Path, owned: list[str]
) -> tuple[list[str], set[str]]:
    """Protect every tracked change and author file, allowing generated caches."""
    raw = _git(
        repository,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored",
        "--",
        *_pathspecs(owned),
        raw=True,
    )
    records = iter(raw.split("\0"))
    tracked = set(
        _git(repository, "ls-files", "-z", "--", *_pathspecs(owned), raw=True).split(
            "\0"
        )
    )
    blocked, generated = [], set()
    for record in records:
        if not record:
            continue
        status, relative = record[:2], record[3:]
        if "R" in status or "C" in status:
            original = next(records, "")
            blocked.append(f"{status} {original} -> {relative}")
            continue
        if status not in {"??", "!!"}:
            # Tracked .pyc/tool metadata is still authored, protected input.
            blocked.append(f"{status} {relative}")
            continue
        path = repository / relative
        if path.is_dir() and not path.is_symlink():
            candidates = [
                child
                for child in path.rglob("*")
                if child.is_file() or child.is_symlink()
            ]
            if not candidates:
                blocked.append(f"{status} {relative}")
        else:
            candidates = [path]
        for candidate in candidates:
            name = candidate.relative_to(repository)
            if name.as_posix() in tracked:
                # An ignored directory entry may contain clean tracked files.
                # Their own changed status (if any) is handled separately.
                continue
            if _generated_cache_file(candidate, name):
                generated.add(name.as_posix())
            else:
                blocked.append(f"{status} {name.as_posix()}")
    return blocked, generated


def _change_summary(changes: list[str]) -> str:
    shown = "; ".join(json.dumps(change, ensure_ascii=False) for change in changes[:12])
    return shown + (
        f"; and {len(changes) - 12} more paths" if len(changes) > 12 else ""
    )


@contextmanager
def _repository_lock(git_dir, timeout=30):
    with (git_dir / "lifeworld-promotion.lock").open("a") as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise PromotionError(
                        "Another source promotion is running; retry shortly"
                    )
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _write_journal(path, value):
    temporary = path.with_suffix(".tmp")
    write_json(temporary, value)
    os.replace(temporary, path)


def _recover(repository, journal_path):
    """Finish a published commit or undo only our interrupted file replacement."""
    if not journal_path.exists():
        return
    journal = json.loads(journal_path.read_text())
    work = Path(journal["work"])
    target = repository / journal["source_path"]
    backup = work / "backup"
    # The candidate was recorded before publishing HEAD. A later unrelated
    # commit is allowed, but an unrelated reset must never be overwritten.
    published = (
        subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "merge-base",
                "--is-ancestor",
                journal["commit"],
                "HEAD",
            ],
            capture_output=True,
        ).returncode
        == 0
    )
    if published:
        _git(
            repository, "reset", "-q", "HEAD", "--", *_pathspecs(journal["owned_paths"])
        )
    else:
        if target.exists() and (backup.exists() or not journal["had_target"]):
            if _tree_digest(target) != journal["source_tree_digest"]:
                raise PromotionError(
                    "Interrupted promotion has subsequent local package edits; preserve them before retrying"
                )
            shutil.rmtree(target)
        if backup.exists():
            backup.rename(target)
        for entry in journal["files"]:
            path = repository / entry["path"]
            before = (work / entry["before"]).read_bytes() if entry["before"] else None
            after = (work / entry["after"]).read_bytes() if entry["after"] else None
            current = path.read_bytes() if path.exists() else None
            if current == before:
                continue
            if current != after:
                raise PromotionError(
                    "Interrupted source registration has local edits; preserve them before retrying"
                )
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
    journal_path.unlink()
    shutil.rmtree(work, ignore_errors=True)


def _validate_archive(source, destination):
    with zipfile.ZipFile(source) as archive:
        names = [member.filename for member in archive.infolist()]
        if len(names) != len(set(names)):
            raise PromotionError("Source ZIP contains duplicate paths")
        for member in archive.infolist():
            path = Path(member.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or ".git" in path.parts
                or "\\" in member.filename
            ):
                raise PromotionError(f"Invalid source ZIP path: {member.filename}")
            if (member.external_attr >> 16) & 0o170000 == 0o120000:
                raise PromotionError("Source ZIP cannot contain symbolic links")
    root = unpack_source(source, destination)
    # zipfile.extractall does not preserve executable flags. Retain them for
    # project-owned scripts while keeping every file's exact uploaded bytes.
    with zipfile.ZipFile(source) as archive:
        for member in archive.infolist():
            path = destination / member.filename
            if path.is_file() and member.create_system == 3:
                path.chmod(0o755 if (member.external_attr >> 16) & 0o111 else 0o644)
    return root


def _registrations(manifest, repository):
    """One component pointer; all author files stay in their original project."""
    source = f"{manifest.kind}/{manifest.package_id}/{manifest.version}"
    result = {}
    for kind, component_file in (
        ("app", manifest.app),
        ("organization", manifest.organization),
    ):
        if not component_file:
            continue
        if kind == "app" and manifest.value.get("app_contract"):
            component = json.loads(
                (manifest.root / manifest.value["app_contract"]).read_text()
            )
            component_id = component.get("app_id", manifest.package_id)
        else:
            component = json.loads((manifest.root / component_file).read_text())
            component_id = component["app_id" if kind == "app" else "package_id"]
        if not isinstance(component_id, str) or not re.fullmatch(
            r"[a-z0-9_-]+", component_id
        ):
            raise PromotionError("Invalid source component identity")
        path = f"packages/.sources/{kind}/{component_id}/{manifest.version}.json"
        existing = repository / path
        if existing.exists():
            registration = json.loads(existing.read_text())
            if (
                registration.get("source") != source
                or registration.get("component") != kind
            ):
                raise PromotionError(
                    f"Component {kind}://{component_id}@{manifest.version} is registered to another source project"
                )
        direct = repository / "packages" / kind / component_id / manifest.version
        if direct.exists() and direct != repository / "packages" / source:
            raise PromotionError(
                f"Component {kind}://{component_id}@{manifest.version} has another direct source project"
            )
        result[path] = {
            "schema_id": "lifeworld.source-registration",
            "engine_version": ENGINE_VERSION,
            "source": source,
            "component": kind,
        }
    return result


def promote_package(
    source: str | Path,
    repository: str | Path,
    *,
    build_id: str,
    build_revision: int,
    source_digest: str,
    artifact_digest: str,
    package_id: str,
    package_kind: str,
    package_version: str,
    author: str,
) -> dict:
    """Commit the exact uploaded ZIP project, never a mutable build directory.

    ``source_digest`` is the platform's SHA256 of the complete uploaded ZIP.
    The caller must select an actually compiled build to become recommended.
    This operation validates its identity and keeps its own durable Git receipt.
    """
    source, repository = Path(source).resolve(), Path(repository).resolve()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", build_id) or build_id in {".", ".."}:
        raise PromotionError("Invalid source build ID")
    if (
        not isinstance(build_revision, int)
        or isinstance(build_revision, bool)
        or build_revision < 1
    ):
        raise PromotionError("A positive, exact build revision is required")
    if not author or not artifact_digest:
        raise PromotionError(
            "Source promotion requires author and compiled artifact identity"
        )
    if not re.fullmatch(r"[a-f0-9]{64}", source_digest):
        raise PromotionError("Source promotion requires the original ZIP SHA256")
    archive_bytes = source.read_bytes() if source.is_file() else None
    if (
        archive_bytes is None
        or hashlib.sha256(archive_bytes).hexdigest() != source_digest
    ):
        raise PromotionError("Uploaded source ZIP is missing or its SHA256 changed")
    if Path(_git(repository, "rev-parse", "--show-toplevel")).resolve() != repository:
        raise PromotionError("Promotion repository must be the Git worktree root")
    git_dir = Path(_git(repository, "rev-parse", "--absolute-git-dir"))
    # Follow Git's configured repository/environment identity, including any
    # company commit policy. Check before recovery or source/index mutations.
    for variable in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        try:
            _git(repository, "var", variable)
        except PromotionError as error:
            raise PromotionError(
                f"Git commit identity is unavailable ({variable}); configure "
                "user.name and user.email in the Engine repository using your "
                "organization-approved identity before source promotion"
            ) from error
    journal_path = git_dir / "lifeworld-promotion-transaction.json"
    provenance = dict(
        build_id=build_id,
        build_revision=build_revision,
        source_digest=source_digest,
        artifact_digest=artifact_digest,
        package_id=package_id,
        package_kind=package_kind,
        package_version=package_version,
    )
    with _repository_lock(git_dir):
        _recover(repository, journal_path)
        if _git(repository, "ls-files", "--unmerged") or any(
            (git_dir / name).exists()
            for name in (
                "MERGE_HEAD",
                "CHERRY_PICK_HEAD",
                "REVERT_HEAD",
                "rebase-merge",
                "rebase-apply",
            )
        ):
            raise PromotionError(
                "Finish the repository merge, rebase or cherry-pick before source promotion"
            )
        receipt_path = f"packages/.promotions/{build_id}.json"
        committed_receipt = subprocess.run(
            ["git", "-C", str(repository), "show", f"HEAD:{receipt_path}"],
            text=True,
            capture_output=True,
        )
        previous_receipt = None
        if committed_receipt.returncode == 0:
            previous_receipt = json.loads(committed_receipt.stdout)
            if any(
                previous_receipt.get(key) != value for key, value in provenance.items()
            ):
                raise PromotionError(
                    "This build ID already has a different source promotion receipt"
                )

        work = Path(tempfile.mkdtemp(prefix="lifeworld-promotion-", dir=git_dir))
        try:
            snapshot = work / "uploaded.zip"
            snapshot.write_bytes(archive_bytes)
            project = _validate_archive(snapshot, work / "upload")
            manifest = load_manifest(project)
            if (manifest.package_id, manifest.kind, manifest.version) != (
                package_id,
                package_kind,
                package_version,
            ):
                raise PromotionError(
                    "Source manifest does not match the selected compiled revision"
                )
            source_path = (
                f"packages/{manifest.kind}/{manifest.package_id}/{manifest.version}"
            )
            target = repository / source_path
            if not target.resolve().is_relative_to(repository / "packages"):
                raise PromotionError("Package destination leaves the repository")
            for path in [target, *target.parents]:
                if path == repository:
                    break
                if path.is_symlink():
                    raise PromotionError(
                        "Package destination must not traverse symbolic links"
                    )
            registrations = _registrations(manifest, repository)
            recommendation_path = (
                f"packages/.recommendations/{manifest.kind}/{manifest.package_id}.json"
            )
            components = {
                Path(relative).parts[
                    2
                ]: f"{Path(relative).parts[2]}://{Path(relative).parts[3]}@{manifest.version}"
                for relative in registrations
            }
            recommendation = {
                "schema_id": "lifeworld.recommended-source",
                "engine_version": ENGINE_VERSION,
                "build_id": build_id,
                "package_kind": package_kind,
                "package_id": package_id,
                "package_version": package_version,
                "source_digest": source_digest,
                "components": components,
            }
            selected_components = {ref.split("@", 1)[0] for ref in components.values()}
            for marker in (repository / "packages/.recommendations").glob("*/*.json"):
                if marker == repository / recommendation_path:
                    continue
                try:
                    if marker.is_symlink():
                        raise ValueError("symbolic link")
                    other = json.loads(marker.read_text())
                    other_components = other["components"]
                    if not isinstance(other_components, dict) or not all(
                        isinstance(ref, str) for ref in other_components.values()
                    ):
                        raise ValueError("invalid components")
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise PromotionError(
                        f"Invalid existing recommendation marker: {marker.relative_to(repository)}"
                    ) from error
                conflicts = selected_components.intersection(
                    ref.split("@", 1)[0] for ref in other_components.values()
                )
                if conflicts:
                    raise PromotionError(
                        f"Recommended component already belongs to another package ({marker.relative_to(repository)}): {', '.join(sorted(conflicts))}"
                    )
            removed_registrations = []
            for pointer in (repository / "packages/.sources").glob("*/*/*.json"):
                try:
                    registration = json.loads(pointer.read_text())
                except (OSError, ValueError):
                    continue
                relative = pointer.relative_to(repository).as_posix()
                if (
                    registration.get("source") == source_path.removeprefix("packages/")
                    and relative not in registrations
                ):
                    removed_registrations.append(relative)
            owned = [
                source_path,
                receipt_path,
                recommendation_path,
                *registrations,
                *removed_registrations,
            ]
            for relative in owned:
                path = repository / relative
                if not path.resolve().is_relative_to(repository / "packages") or any(
                    parent.is_symlink()
                    for parent in [path, *path.parents]
                    if parent != repository and repository in parent.parents
                ):
                    raise PromotionError(
                        "Source registration leaves the repository or traverses a symbolic link"
                    )
            dirty, generated_cache = _working_tree_changes(repository, owned)
            if dirty:
                raise PromotionError(
                    "Package or provenance has uncommitted local changes; commit or preserve them before promotion: "
                    + _change_summary(dirty)
                )
            ignored_cache_paths = {
                Path(path).relative_to(source_path).as_posix()
                for path in generated_cache
                if Path(path).is_relative_to(source_path)
            }
            old_head = _git(repository, "rev-parse", "HEAD")
            tree_digest = _tree_digest(project)
            # A historical receipt does not mean this revision is still installed.
            # Selecting A after B (including the same content version) must
            # restore A's exact source and registrations, not just its badge.
            if (
                previous_receipt is not None
                and target.is_dir()
                and _tree_digest(target, ignored_paths=ignored_cache_paths)
                == tree_digest
                and not removed_registrations
                and (repository / recommendation_path).is_file()
                and json.loads((repository / recommendation_path).read_text())
                == recommendation
                and all(
                    (repository / relative).is_file()
                    and json.loads((repository / relative).read_text()) == registration
                    for relative, registration in registrations.items()
                )
            ):
                return {
                    **previous_receipt,
                    "status": "promoted",
                    "commit": _git(
                        repository, "log", "-1", "--format=%H", "--", receipt_path
                    ),
                    "idempotent": True,
                }
            receipt = {
                **provenance,
                "author": author,
                "source_tree_digest": tree_digest,
                "source_path": source_path,
                "receipt_path": receipt_path,
                "recommendation_path": recommendation_path,
                "registrations": list(registrations),
                "removed_registrations": removed_registrations,
                "base_commit": old_head,
                "promoted_at": datetime.now(timezone.utc).isoformat(),
            }
            write_json(work / "receipt.json", receipt)
            staged_root = work / "tree"
            staged_target = staged_root / source_path
            staged_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(project, staged_target)
            write_json(staged_root / receipt_path, receipt)
            write_json(staged_root / recommendation_path, recommendation)
            for relative, registration in registrations.items():
                write_json(staged_root / relative, registration)
            env = {"GIT_INDEX_FILE": str(work / "index")}
            _git(repository, "read-tree", old_head, env=env)
            _git(
                repository,
                "-c",
                "core.autocrlf=false",
                f"--work-tree={staged_root}",
                "add",
                "-f",
                "-A",
                "--",
                *_pathspecs(owned),
                env=env,
            )
            # Source-provided Git attributes must not silently transform the
            # selected upload. Check the staged blobs against the exact files.
            for file in staged_root.rglob("*"):
                if file.is_file():
                    relative = file.relative_to(staged_root).as_posix()
                    raw_hash = _git(
                        repository, "hash-object", "--no-filters", str(file)
                    )
                    staged_hash = _git(repository, "rev-parse", ":" + relative, env=env)
                    if raw_hash != staged_hash:
                        raise PromotionError(
                            f"Git attributes transform source bytes: {relative}; remove that transformation before promotion"
                        )
            tree = _git(repository, "write-tree", env=env)
            message = f"Promote {package_kind}/{package_id}@{package_version} revision {build_revision}\n\nSource-Build: {build_id}\nSource-SHA256: {source_digest}\nPromoted-By: {author}\n"
            commit = _git(
                repository, "commit-tree", tree, "-p", old_head, input=message
            )
            # Recheck immediately before publishing. Caches cannot veto the
            # source update; tracked and authored changes still fail closed.
            changed, _ = _working_tree_changes(repository, owned)
            if _git(repository, "rev-parse", "HEAD") != old_head or changed:
                raise PromotionError(
                    "Repository changed during promotion; retry using the current state: "
                    + _change_summary(changed)
                )
            files = []
            for index, relative in enumerate(
                [
                    receipt_path,
                    recommendation_path,
                    *registrations,
                    *removed_registrations,
                ]
            ):
                after = (
                    None if relative in removed_registrations else f"after-{index}.json"
                )
                if after:
                    shutil.copy2(staged_root / relative, work / after)
                existing = repository / relative
                before = f"before-{index}.json" if existing.exists() else None
                if before:
                    shutil.copy2(existing, work / before)
                files.append({"path": relative, "before": before, "after": after})
            journal = {
                "work": str(work),
                "source_path": source_path,
                "receipt_path": receipt_path,
                "source_tree_digest": tree_digest,
                "had_target": target.exists(),
                "commit": commit,
                "owned_paths": owned,
                "files": files,
            }
            _write_journal(journal_path, journal)
            if target.exists():
                target.rename(work / "backup")
            target.parent.mkdir(parents=True, exist_ok=True)
            staged_target.rename(target)
            for entry in files:
                path = repository / entry["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                if entry["after"]:
                    shutil.copy2(work / entry["after"], path)
                elif path.exists():
                    path.unlink()
            _git(
                repository,
                "update-ref",
                "-m",
                f"promote {build_id}",
                "HEAD",
                commit,
                old_head,
            )
            _recover(repository, journal_path)
            return {
                **receipt,
                "status": "promoted",
                "commit": commit,
                "idempotent": False,
            }
        except BaseException:
            if journal_path.exists():
                _recover(repository, journal_path)
            raise
        finally:
            if not journal_path.exists():
                shutil.rmtree(work, ignore_errors=True)
