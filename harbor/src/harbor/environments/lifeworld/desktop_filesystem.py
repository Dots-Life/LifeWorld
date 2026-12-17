"""Materialize a compiler-produced desktop overlay into the persona VM."""

from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath
from typing import Any, Protocol


class OverlayTransport(Protocol):
    async def apply_overlay(self, entries: tuple[dict[str, Any], ...]) -> None: ...


SCHEMA_ID = "lifeworld.agent-filesystem"
_ROOT_DIRECTORY = {
    "home": "",
    "desktop": "Desktop",
    "documents": "Documents",
    "downloads": "Downloads",
    "pictures": "Pictures",
}


class DesktopFilesystemMaterializer:
    """Validate and apply one immutable controller-side filesystem manifest."""

    def __init__(
        self,
        *,
        bundle_root: Path,
        manifest: dict[str, Any],
        persona_user: str,
        transport: OverlayTransport,
    ) -> None:
        self.bundle_root = bundle_root.resolve()
        self.persona_user = persona_user
        self.transport = transport
        if manifest.get("schema_id") != SCHEMA_ID:
            raise ValueError("unsupported agent filesystem schema")
        rows = manifest.get("entries")
        if not isinstance(rows, list):
            raise ValueError("agent filesystem entries must be a list")
        self.entries = tuple(self._entry(row) for row in rows)

    def _entry(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("agent filesystem entry must be an object")
        op = str(value.get("op", ""))
        if op not in {"add", "replace", "remove"}:
            raise ValueError("invalid agent filesystem operation")
        target_value = value.get("target")
        if not isinstance(target_value, dict):
            raise ValueError("agent filesystem target must be an object")
        root = str(target_value.get("root", ""))
        relative = self._relative(target_value.get("path"))
        if root == "removable_media":
            target = PurePosixPath("/media") / self.persona_user / relative
        elif root == "browser":
            # A closed data-only namespace; never allow Preferences, extensions,
            # executable files, credentials or arbitrary profile paths.
            from harbor_cua.guest_paths import BROWSER_PROFILE

            if relative.as_posix() not in {"History", "Bookmarks"}:
                raise ValueError("browser overlay permits only History and Bookmarks")
            target = PurePosixPath(BROWSER_PROFILE) / "Default" / relative
        elif root in _ROOT_DIRECTORY:
            target = PurePosixPath("/home") / self.persona_user
            directory = _ROOT_DIRECTORY[root]
            if directory:
                target /= directory
            target /= relative
        else:
            raise ValueError("invalid agent filesystem logical root")
        result = {"op": op, "target": target.as_posix()}
        if op == "remove":
            return result

        source_relative = self._relative(value.get("source"))
        source = (self.bundle_root / source_relative).resolve()
        if (
            self.bundle_root not in source.parents
            or not source.is_file()
            or source.is_symlink()
        ):
            raise ValueError("agent filesystem source escapes its bundle")
        digest = str(value.get("digest", ""))
        expected = digest.removeprefix("sha256:")
        actual = hashlib.sha256(source.read_bytes()).hexdigest()
        if len(expected) != 64 or actual != expected:
            raise ValueError("agent filesystem blob digest mismatch")
        size = int(value.get("size", -1))
        if source.stat().st_size != size:
            raise ValueError("agent filesystem blob size mismatch")
        mode = int(value.get("mode", 0o644))
        mtime = int(value.get("mtime", 0))
        if mode < 0 or mode > 0o777 or mtime < 0:
            raise ValueError("invalid agent filesystem file metadata")
        result.update(
            {
                "source": source,
                "digest": digest,
                "mode": mode,
                "mtime": mtime,
            }
        )
        return result

    @staticmethod
    def _relative(value: Any) -> PurePosixPath:
        raw = str(value or "").strip()
        path = PurePosixPath(raw)
        if (
            not raw
            or path.is_absolute()
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise ValueError("agent filesystem path must be relative")
        return path

    async def materialize(self) -> None:
        await self.transport.apply_overlay(self.entries)
