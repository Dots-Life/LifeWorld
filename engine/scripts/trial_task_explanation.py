"""Read the trial's sealed Task projection for the operator's task description."""

from functools import lru_cache
import hashlib
import json
import re
from pathlib import Path, PurePosixPath


def _initial_files(task_path):
    """Project sealed user-file overlays, never the live or controller filesystem."""
    root = Path(task_path) / "environment/lifeworld-agent-files"
    try:
        manifest = json.loads((root / "manifest.json").read_text())
    except (OSError, ValueError):
        return {"available": False, "reason": "未封存初始文件清单，不能推断为空目录"}
    if manifest.get("schema_id") != "lifeworld.agent-filesystem":
        return {"available": False, "reason": "初始文件清单格式不受支持"}
    files, removed = {}, []
    for entry in manifest.get("entries", []):
        target = entry.get("target", {})
        relative = PurePosixPath(str(target.get("path", "")))
        logical_root = target.get("root")
        if (not logical_root or relative.is_absolute() or ".." in relative.parts
                or not relative.parts):
            continue
        # Home/Documents/x and documents/x refer to the same guest file.
        aliases = {"Documents": "documents", "Desktop": "desktop",
                   "Downloads": "downloads", "Pictures": "pictures"}
        if logical_root == "home" and relative.parts[0] in aliases:
            logical_root = aliases[relative.parts[0]]
            relative = PurePosixPath(*relative.parts[1:])
        key = (logical_root, relative.as_posix())
        if entry.get("op") == "remove":
            files = {k: v for k, v in files.items()
                     if not (k[0] == key[0] and (k[1] == key[1]
                             or k[1].startswith(key[1] + "/")))}
            removed.append({"root": key[0], "path": key[1]})
            continue
        if entry.get("op") not in {"add", "replace"}:
            continue
        row = {"root": key[0], "path": key[1],
               **{k: entry[k] for k in ("origin", "size", "mime", "digest") if k in entry}}
        # Only read small text blobs inside this sealed user-file bundle.
        source = PurePosixPath(str(entry.get("source", "")))
        if (len(source.parts) == 2 and source.parts[0] == "blobs"
                and all(c in "0123456789abcdef" for c in source.parts[1])
                and len(source.parts[1]) == 64):
            blob = root.joinpath(*source.parts)
            if (blob.resolve().is_relative_to(root.resolve()) and not blob.is_symlink()
                    and str(entry.get("mime", "")).startswith("text/")):
                try:
                    if blob.stat().st_size <= 64000:
                        content = blob.read_bytes()
                        if "sha256:" + hashlib.sha256(content).hexdigest() == entry.get("digest"):
                            text = content.decode("utf-8")
                            row["preview"] = text[:8000]
                            row["preview_truncated"] = len(text) > 8000
                except (OSError, UnicodeError):
                    pass
        files[key] = row
    return {"available": True, "source": "sealed_agent_filesystem",
            "base_pack": manifest.get("base_pack"),
            "files": [files[k] for k in sorted(files)], "removed": removed,
            "scope": "交接时初始化的用户资料；不含 Agent 后续生成的文件，也不是系统镜像的完整磁盘清单。"}


def load_task_explanation(task_path):
    if not task_path:
        return {"available": False, "reason": "没有封存任务路径"}
    path = Path(task_path) / "environment/lifeworld-engine/task.json"
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {"available": False, "reason": "封存任务投影不可读"}
    result = _read(str(path), stat.st_mtime_ns, stat.st_size)
    if not result.get("available"):
        return result
    source = Path(task_path) / "environment/lifeworld-engine/review/task-source.json"
    return {**result, "source_spec": _review_source(source, result)}


@lru_cache(maxsize=128)
def _read(path, _mtime, _size):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {"available": False, "reason": "封存任务投影读取失败"}
    if (
        value.get("schema_id") != "lifeworld.task-package"
        or value.get("projection") != "engine"
    ):
        return {"available": False, "reason": "任务投影格式不受支持"}
    actors = value.get("actors", {})

    def actor(row, principal=False):
        # Only authored role/context declarations. Never project controller env,
        # model keys, filesystem roots, process handles or Engine implementation.
        row = {**row, **row.get("policy", {})}
        result = {
            key: row[key]
            for key in (
                "actor_id",
                "display_name",
                "persona",
                "role",
                "facts",
                "constraints",
                "objectives",
                "authority",
                "scenario",
                "model_profile",
                "strategy_mode",
                "system_prompt",
                "projection",
            )
            if key in row
        }
        result["principal"] = principal
        return result

    members = actors.get("members", [])
    if not isinstance(members, list):
        return {"available": False, "reason": "角色投影格式不受支持"}
    return {
        "available": True,
        "source": "sealed_engine_projection",
        "task_id": value["task_id"],
        "release_id": value.get("release_id"),
        "version": value.get("version"),
        "persona": value.get("persona", {}),
        "world": value.get("world", {}),
        "initial_filesystem": _initial_files(Path(path).parents[2]),
        "opening": {
            key: val
            for key, val in (value.get("opening") or {}).items()
            if key in {"starts_at", "handoff_at", "script", "description", "steps"}
        },
        "apps": [
            {
                key: app[key]
                for key in (
                    "app_id",
                    "display_name",
                    "version",
                    "category",
                    "domain",
                    "description",
                    "interfaces",
                )
                if key in app
            }
            | {"interfaces": value.get("app_interfaces", {}).get(app["app_id"], [])}
            for app in value.get("apps", [])
        ],
        "contact_books": [
            {"instance_id": plugin.get("instance_id"),
             "contacts": [{k: contact[k] for k in ("person_id", "name", "handle", "organization")
                           if k in contact}
                          for contact in plugin.get("binding", {}).get("contacts", [])]}
            for plugin in value.get("python_plugins", [])
            if plugin.get("binding", {}).get("contacts")
        ],
        "actors": [
            actor(actors.get("principal", {}), True),
            *[actor(row) for row in members],
        ],
    }


REVIEW_SCHEMA = "lifeworld.task-review-source"
MAX_REVIEW_BYTES = 1024 * 1024


def make_review_source(*, task_id, task_version, source_name, source_sha256, markdown):
    """Build reviewer-only provenance; callers must seal it outside Agent files.

    source_sha256 identifies the complete source document. markdown_sha256
    binds this exact task section. Loading verifies the section and task/version;
    it cannot re-hash the complete source document when that file is not archived.
    """
    if not all(isinstance(value, str) and value for value in
               (task_id, task_version, source_name, source_sha256, markdown)):
        raise ValueError("review source requires non-empty string fields")
    if not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("source_sha256 must be a lowercase SHA256 digest")
    if len(markdown.encode("utf-8")) > MAX_REVIEW_BYTES // 2:
        raise ValueError("task source section exceeds reviewer preview limit")
    return {"schema_id": REVIEW_SCHEMA, "visibility": "reviewer_only",
            "task_id": task_id, "task_version": task_version,
            "source_name": source_name, "source_sha256": source_sha256,
            "markdown": markdown,
            "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest()}


def _review_source(path, task):
    if not path.exists():
        return {"available": False, "reason": "此版本未封存完整原题稿；下方 Agent 委托不等于原题全文。"}
    if path.is_symlink() or not path.resolve().is_relative_to(path.parents[3].resolve()):
        return {"available": False, "reason": "原题稿路径不属于本次封存任务。"}
    try:
        stat = path.stat()
        if stat.st_size > MAX_REVIEW_BYTES:
            raise ValueError("原题稿超过读取上限")
        return _read_review_source(str(path), stat.st_mtime_ns, stat.st_size,
                                   task.get("task_id"), task.get("version"))
    except (OSError, ValueError) as error:
        return {"available": False, "reason": "原题稿读取失败：" + str(error)}


@lru_cache(maxsize=128)
def _read_review_source(path, _mtime, _size, task_id, task_version):
    try:
        value = json.loads(Path(path).read_text())
        if not isinstance(value, dict) or value.get("schema_id") != REVIEW_SCHEMA:
            raise ValueError("原题稿格式不受支持")
        if value.get("visibility") != "reviewer_only":
            raise ValueError("原题稿未声明审查者可见范围")
        if value.get("task_id") != task_id or value.get("task_version") != task_version:
            raise ValueError("原题稿与本次任务 ID / 版本不匹配")
        expected = make_review_source(**{key: value.get(key) for key in
            ("task_id", "task_version", "source_name", "source_sha256", "markdown")})
        if value.get("markdown_sha256") != expected["markdown_sha256"]:
            raise ValueError("原题稿正文 SHA256 不匹配")
        return {"available": True, **expected,
                "source": "sealed_engine_review_sidecar",
                "verified": "task_id, task_version, markdown_sha256"}
    except (OSError, ValueError, TypeError) as error:
        return {"available": False, "reason": "原题稿校验失败：" + str(error)}
