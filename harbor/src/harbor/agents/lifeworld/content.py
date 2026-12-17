"""Display native tool content, storing inline screenshots as ATIF attachments."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}


def observation_content(value, root: Path):
    if isinstance(value, str):
        return value
    parts = []

    def visit(item):
        if isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, dict):
            kind = item.get("type")
            if kind == "image":
                if "image_urls" in item:
                    for url in item["image_urls"]:
                        if url.startswith("data:") and ";base64," in url:
                            media, data = url[5:].split(";base64,", 1)
                            visit({"type": "image", "mimeType": media, "data": data})
                        else:
                            parts.append({"type": "text", "text": "Image URL: " + url})
                    return
                source = item.get("source") or item
                media = source.get("media_type") or source.get("mimeType")
                data = source.get("data")
                if media not in _EXTENSIONS or not isinstance(data, str):
                    raise ValueError(
                        "native screenshot has unsupported media or no data"
                    )
                raw = base64.b64decode(data, validate=True)
                name = (
                    "images/"
                    + hashlib.sha256(raw).hexdigest()
                    + "."
                    + _EXTENSIONS[media]
                )
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    path.write_bytes(raw)
                parts.append(
                    {"type": "image", "source": {"path": name, "media_type": media}}
                )
            elif kind == "text":
                parts.append({"type": "text", "text": item["text"]})
            elif "content" in item:
                visit(item["content"])
                extra = {k: v for k, v in item.items() if k != "content"}
                if extra:
                    parts.append(
                        {"type": "text", "text": json.dumps(extra, ensure_ascii=False)}
                    )
            else:
                parts.append(
                    {"type": "text", "text": json.dumps(item, ensure_ascii=False)}
                )
        else:
            parts.append({"type": "text", "text": json.dumps(item, ensure_ascii=False)})

    visit(value)
    if all(part["type"] == "text" for part in parts):
        return "\n".join(part["text"] for part in parts)
    return parts


def terminal_text(value):
    """Readable tool output for the video panel, without embedding image bytes."""
    from .events import project

    def render(item):
        if isinstance(item, str):
            return item
        if isinstance(item, list):
            return "\n".join(render(child) for child in item)
        if isinstance(item, dict):
            if item.get("type") == "text":
                return render(item.get("text", ""))
            if item.get("type") == "binary_observation":
                return "[image or binary attachment]"
            if "content" in item:
                return render(item["content"])
        return json.dumps(item, ensure_ascii=False)

    return render(project(value))
