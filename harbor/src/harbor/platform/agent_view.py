"""Readable view of a Trial's raw model I/O (``sidecar/agent.jsonl``).

Each JSONL line is one agent conversation in OpenAI chat format. Files reach
gigabytes because screenshots are inlined as base64, so the browser never
receives the file: one streaming pass builds a compact index (per-conversation
summary plus text truncated with its original length), cached next to the
source and rebuilt when the source changes. A conversation's turns are sent
only when it is opened; screenshots are decoded one at a time on request.
"""

import base64
import json
import os
import re
import stat
from pathlib import Path

from fastapi import HTTPException

SOURCE = Path("sidecar/agent.jsonl")
CACHE_NAME = "agent.view.json"
# Bump when the cached view model changes shape.
VIEW_VERSION = 1
LIMITS = {"system": 6000, "text": 6000, "reasoning": 6000, "tool": 3000, "args": 3000}
IMAGE_NAME = re.compile(r"agent-image-(\d{1,6})-(\d{1,6})-(\d{1,4})\.(png|jpg)")
_IMAGE_DATA = re.compile(r"data:(image/(?:png|jpeg));base64,(.+)", re.DOTALL)
_IMAGE_MAGIC = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}


def _clip(text, limit: int) -> dict:
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    if len(text) <= limit:
        return {"t": text}
    return {"t": text[:limit], "full": len(text)}


def _blocks(content) -> tuple[str, list[str]]:
    """Text and image media types of a message's content, in order."""
    if isinstance(content, str):
        return content, []
    texts, images = [], []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(block.get("text") or "")
        elif block.get("type") == "image_url":
            url = (block.get("image_url") or {}).get("url") or ""
            found = _IMAGE_DATA.match(url[:64])
            images.append("png" if found and found[1] == "image/png" else "jpg")
    return "\n".join(texts), images


def _turn(message: dict, line: int, index: int) -> dict:
    role = message.get("role") or "?"
    text, images = _blocks(message.get("content"))
    limit = LIMITS["system"] if role == "system" else (
        LIMITS["tool"] if role == "tool" else LIMITS["text"]
    )
    turn = {"role": role, "text": _clip(text, limit)}
    if message.get("reasoning_content"):
        turn["reasoning"] = _clip(message["reasoning_content"], LIMITS["reasoning"])
    calls = message.get("tool_calls") or []
    if calls:
        turn["calls"] = [
            {
                "name": (call.get("function") or {}).get("name") or "?",
                "args": _clip((call.get("function") or {}).get("arguments") or "", LIMITS["args"]),
            }
            for call in calls
            if isinstance(call, dict)
        ]
    if images:
        turn["images"] = [
            f"agent-image-{line}-{index}-{n}.{suffix}" for n, suffix in enumerate(images)
        ]
    return turn


def _summary(record: dict, line: int) -> dict:
    messages = [m for m in record.get("messages") or [] if isinstance(m, dict)]
    meta = record.get("metadata") or {}
    first_user = next((m for m in messages if m.get("role") == "user"), None)
    return {
        "line": line,
        "agent_id": record.get("agent_id") or "",
        "model": meta.get("model") or "",
        "principal": meta.get("principal") or "",
        "created_at": meta.get("create_time") or "",
        "finished_at": meta.get("finish_time") or meta.get("update_time") or "",
        "tokens": meta.get("total_tokens"),
        "messages": len(messages),
        "assistant_turns": sum(1 for m in messages if m.get("role") == "assistant"),
        "tool_calls": sum(len(m.get("tool_calls") or []) for m in messages),
        "images": sum(len(_blocks(m.get("content"))[1]) for m in messages),
        "tools": [
            (tool.get("function") or {}).get("name")
            for tool in record.get("tools") or []
            if isinstance(tool, dict)
        ],
        "opening": _clip(_blocks(first_user.get("content"))[0] if first_user else "", 400),
    }


def _open_source(trial: Path):
    """The trial's agent.jsonl as an open regular file, never via a symlink."""
    path = trial / SOURCE
    if (trial / "sidecar").is_symlink() or path.is_symlink():
        raise HTTPException(404, "轨迹源文件不存在")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise HTTPException(404, "轨迹源文件不存在") from error
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise HTTPException(404, "轨迹源文件不存在")
    return stream


def _source_key(stream) -> dict:
    info = os.fstat(stream.fileno())
    return {"version": VIEW_VERSION, "bytes": info.st_size, "mtime_ns": info.st_mtime_ns}


def _build(trial: Path) -> dict:
    with _open_source(trial) as stream:
        key = _source_key(stream)
        conversations, turns = [], []
        for line, raw in enumerate(stream):
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                conversations.append({"line": line, "error": "这一行不是有效的 JSON"})
                turns.append([])
                continue
            conversations.append(_summary(record, line))
            turns.append(
                [
                    _turn(message, line, index)
                    for index, message in enumerate(record.get("messages") or [])
                    if isinstance(message, dict)
                ]
            )
    return {"key": key, "conversations": conversations, "turns": turns}


def load_view(trial: Path) -> dict:
    """Cached view, rebuilt when agent.jsonl changed (live trials keep writing)."""
    cache = trial / "sidecar" / CACHE_NAME
    with _open_source(trial) as stream:
        key = _source_key(stream)
    if not cache.is_symlink():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if cached.get("key") == key:
                return cached
        except (OSError, ValueError):
            pass
    view = _build(trial)
    if view["key"] == key and not cache.is_symlink():
        temporary = cache.with_name(f".{CACHE_NAME}.{os.getpid()}.tmp")
        try:
            temporary.write_text(
                json.dumps(view, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(temporary, cache)
        except OSError:
            # A read-only archive still gets the view, just without the cache.
            temporary.unlink(missing_ok=True)
    return view


def view_index(trial: Path) -> dict:
    try:
        view = load_view(trial)
    except HTTPException:
        return {"available": False, "conversations": [], "bytes": 0}
    return {
        "available": True,
        "bytes": view["key"]["bytes"],
        # Tool names repeat per conversation; the list sends only their count.
        "conversations": [
            {**{k: v for k, v in row.items() if k != "tools"}, "tool_count": len(row.get("tools") or [])}
            for row in view["conversations"]
        ],
    }


def view_conversation(trial: Path, number: int) -> dict:
    view = load_view(trial)
    if not 0 <= number < len(view["conversations"]):
        raise HTTPException(404, "对话不存在")
    return {**view["conversations"][number], "turns": view["turns"][number]}


def image(trial: Path, name: str) -> tuple[bytes, str]:
    """Decode one screenshot from its message in agent.jsonl."""
    match = IMAGE_NAME.fullmatch(name)
    if match is None:
        raise HTTPException(404, "图片不存在")
    line_number, message_index, image_index = map(int, match.groups()[:3])
    suffix = match[4]
    with _open_source(trial) as stream:
        for current, raw in enumerate(stream):
            if current == line_number:
                break
        else:
            raise HTTPException(404, "图片不存在")
    try:
        messages = json.loads(raw).get("messages") or []
        content = messages[message_index].get("content")
        urls = [
            (block.get("image_url") or {}).get("url") or ""
            for block in content
            if isinstance(block, dict) and block.get("type") == "image_url"
        ]
        found = _IMAGE_DATA.fullmatch(urls[image_index])
    except (ValueError, IndexError, AttributeError, TypeError) as error:
        raise HTTPException(404, "图片不存在") from error
    if found is None or (found[1] == "image/png") != (suffix == "png"):
        raise HTTPException(404, "图片不存在")
    try:
        data = base64.b64decode(found[2], validate=True)
    except ValueError as error:
        raise HTTPException(404, "图片不存在") from error
    # Serve only bytes that really are the declared image type.
    if not data.startswith(_IMAGE_MAGIC[found[1]]):
        raise HTTPException(404, "图片不存在")
    return data, found[1]
