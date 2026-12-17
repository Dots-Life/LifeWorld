"""Gateway-level screenshot compression and dual-watermark image windowing (I-3).

Prevents both HTTP 413 (>16 MiB body) and HTTP 400 (>50 images per request)
across all 6 harnesses and all 3 wire protocols (Anthropic Messages, OpenAI
Chat Completions, and OpenAI Responses) without touching lossless desktop
recordings or requiring a Guest runtime bundle rebuild.

Design:
1. Sawtooth dual-watermark window ``(keep_min, keep_max)`` (default ``(5, 15)``):
   images accumulate untouched up to ``keep_max`` so KV prompt-cache prefixes
   remain 100% stable between collapses; when count exceeds ``keep_max``, the
   oldest chunk is collapsed to compact text placeholders down to ``keep_min``.
2. Hard upper guard ``max_total_images`` (default ``45``, strictly ``< 50``) so
   non-CUA attachments + screenshots can never trip upstream 50-image 400 limits.
3. High-quality JPEG transcoding (``quality=85``, ``subsampling=0`` for crisp
   UI text) for surviving base64 PNG payloads larger than ``64 KiB``, updating
   ``media_type`` / data-URI MIME atomically whenever JPEG is smaller.
"""

from __future__ import annotations

import base64
import copy
import io
import os
import re
from typing import Any

DEFAULT_KEEP_MIN = 5
DEFAULT_KEEP_MAX = 15
DEFAULT_MAX_TOTAL_IMAGES = 45
DEFAULT_JPEG_QUALITY = 85
DEFAULT_MIN_PNG_TRANSCODE_BYTES = 64 * 1024

KEEP_MIN_ENV = "LIFEWORLD_IMAGE_KEEP_MIN"
KEEP_MAX_ENV = "LIFEWORLD_IMAGE_KEEP_MAX"
JPEG_QUALITY_ENV = "LIFEWORLD_IMAGE_JPEG_QUALITY"

_DATA_URI_RE = re.compile(
    r"^data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
_IMAGE_LIMIT_ERROR_RE = re.compile(
    r"maximum number of images|too many images|exceeded.*images.*allowed|image limit",
    re.IGNORECASE,
)

# Per-model adaptive window cap learned from upstream 413 / image-limit 400s.
_adaptive_keep_max: dict[str, int] = {}


def collapsed_image_count(image_count: int, keep_min: int, keep_max: int) -> int:
    """Return how many oldest images a ``(keep_min, keep_max)`` sawtooth window drops.

    Images accumulate untouched up to ``keep_max``; the next image collapses the
    history back to ``keep_min``, and the cycle repeats. Between collapses the
    prompt prefix is completely unchanged, preserving KV cache hits.
    """
    count = max(0, int(image_count))
    if count <= keep_max:
        return 0
    cycle = keep_max - keep_min + 1
    kept = keep_min + ((count - keep_max - 1) % cycle)
    return count - kept


def resolve_image_window(
    model: str | None = None,
) -> tuple[int, int] | None:
    """Resolve active ``(keep_min, keep_max)`` window, or ``None`` if disabled."""
    raw_max = os.environ.get(KEEP_MAX_ENV, "").strip().lower()
    if raw_max in {"0", "off", "false", "none", "disabled"}:
        return None
    keep_max = int(raw_max) if raw_max else DEFAULT_KEEP_MAX
    raw_min = os.environ.get(KEEP_MIN_ENV, "").strip()
    keep_min = int(raw_min) if raw_min else DEFAULT_KEEP_MIN
    if keep_min < 0:
        raise ValueError(f"{KEEP_MIN_ENV} must be >= 0, got {keep_min}")
    if keep_max < keep_min:
        raise ValueError(f"{KEEP_MAX_ENV} must be >= {KEEP_MIN_ENV}")
    keep_max = min(keep_max, DEFAULT_MAX_TOTAL_IMAGES)
    if model and model in _adaptive_keep_max:
        keep_max = min(keep_max, _adaptive_keep_max[model])
    keep_min = min(keep_min, keep_max)
    return keep_min, keep_max


def resolve_jpeg_quality() -> int | None:
    raw = os.environ.get(JPEG_QUALITY_ENV, "").strip().lower()
    if raw in {"0", "off", "false", "none", "disabled"}:
        return None
    quality = int(raw) if raw else DEFAULT_JPEG_QUALITY
    return max(50, min(95, quality))


def is_image_limit_error(exc: BaseException) -> bool:
    return bool(_IMAGE_LIMIT_ERROR_RE.search(str(exc or "")))


def tighten_model_image_cap(model: str | None) -> int | None:
    """Halve the active image window cap for ``model`` after a 413/400 image error."""
    if not model:
        return None
    current = _adaptive_keep_max.get(model, DEFAULT_KEEP_MAX)
    next_cap = max(2, current // 2)
    _adaptive_keep_max[model] = next_cap
    return next_cap


def transcode_png_b64_to_jpeg(
    b64_data: str,
    *,
    quality: int = DEFAULT_JPEG_QUALITY,
    min_bytes: int = DEFAULT_MIN_PNG_TRANSCODE_BYTES,
) -> tuple[str, str, int, int] | None:
    """Convert base64 PNG to high-quality JPEG if smaller; return None if skipped."""
    try:
        raw = base64.b64decode(b64_data, validate=False)
    except Exception:
        return None
    if len(raw) < min_bytes or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            rgb = img.convert("RGB")
            out = io.BytesIO()
            rgb.save(
                out,
                format="JPEG",
                quality=quality,
                subsampling=0,
                optimize=True,
            )
            jpeg_bytes = out.getvalue()
    except Exception:
        return None
    if len(jpeg_bytes) >= len(raw):
        return None
    return (
        base64.b64encode(jpeg_bytes).decode("ascii"),
        "image/jpeg",
        len(raw),
        len(jpeg_bytes),
    )


def _placeholder_block(kind: str, image_index: int) -> dict[str, Any]:
    text = (
        f"[Image omitted: screenshot_index={image_index}. "
        "Older screenshots are dropped from context history to bound request size.]"
    )
    if kind == "responses_input":
        return {"type": "input_text", "text": text}
    return {"type": "text", "text": text}


def _collect_image_refs(
    data: dict[str, Any],
) -> list[tuple[list[Any], int, str]]:
    """Collect mutable ``(container_list, index, protocol_kind)`` refs for all images."""
    refs: list[tuple[list[Any], int, str]] = []

    def _scan_content(content: Any, protocol_kind: str) -> None:
        if not isinstance(content, list):
            return
        for idx, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in {"image", "image_url", "input_image"}:
                refs.append((content, idx, protocol_kind))
            elif btype == "tool_result":
                _scan_content(block.get("content"), protocol_kind)

    messages = data.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict):
                _scan_content(msg.get("content"), "chat")

    inp = data.get("input")
    if isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                continue
            _scan_content(item.get("content"), "responses_input")
            output = item.get("output")
            if isinstance(output, list):
                _scan_content(output, "responses_input")

    return refs


def _transcode_block_in_place(
    block: dict[str, Any],
    *,
    quality: int,
    min_bytes: int,
) -> tuple[int, int] | None:
    """Transcode a PNG image block in place to JPEG; return (before, after) bytes."""
    btype = block.get("type")
    if btype == "image":
        src = block.get("source")
        if (
            isinstance(src, dict)
            and src.get("type") == "base64"
            and str(src.get("media_type") or "").lower() == "image/png"
            and isinstance(src.get("data"), str)
        ):
            converted = transcode_png_b64_to_jpeg(
                src["data"], quality=quality, min_bytes=min_bytes
            )
            if converted is not None:
                new_b64, new_mime, before_b, after_b = converted
                src["data"] = new_b64
                src["media_type"] = new_mime
                return before_b, after_b
    elif btype == "image_url":
        iu = block.get("image_url")
        url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else None)
        if isinstance(url, str):
            m = _DATA_URI_RE.match(url)
            if m and m.group(1).lower() == "image/png":
                converted = transcode_png_b64_to_jpeg(
                    m.group(2), quality=quality, min_bytes=min_bytes
                )
                if converted is not None:
                    new_b64, new_mime, before_b, after_b = converted
                    new_uri = f"data:{new_mime};base64,{new_b64}"
                    if isinstance(iu, dict):
                        iu["url"] = new_uri
                    else:
                        block["image_url"] = new_uri
                    return before_b, after_b
    elif btype == "input_image":
        url = block.get("image_url")
        if isinstance(url, str):
            m = _DATA_URI_RE.match(url)
            if m and m.group(1).lower() == "image/png":
                converted = transcode_png_b64_to_jpeg(
                    m.group(2), quality=quality, min_bytes=min_bytes
                )
                if converted is not None:
                    new_b64, new_mime, before_b, after_b = converted
                    block["image_url"] = f"data:{new_mime};base64,{new_b64}"
                    return before_b, after_b
    return None


def apply_image_policy(
    data: dict[str, Any],
    *,
    keep_min: int | None = None,
    keep_max: int | None = None,
    jpeg_quality: int | None = None,
    min_png_transcode_bytes: int = DEFAULT_MIN_PNG_TRANSCODE_BYTES,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Apply dual-watermark windowing + PNG→JPEG compression to outbound request ``data``.

    Returns ``(effective_data, stats_or_None)``. When no modification is made,
    returns ``(data, None)`` so the caller avoids unnecessary mutation flags.
    """
    model = data.get("model") if isinstance(data.get("model"), str) else None
    window = (
        (keep_min, keep_max)
        if keep_min is not None and keep_max is not None
        else resolve_image_window(model)
    )
    quality = jpeg_quality if jpeg_quality is not None else resolve_jpeg_quality()

    # Fast path: check if there are any images before deep-copying.
    initial_refs = _collect_image_refs(data)
    if not initial_refs:
        return data, None

    total = len(initial_refs)
    remove_count = 0
    if window is not None:
        w_min, w_max = window
        remove_count = collapsed_image_count(total, w_min, w_max)
        if total - remove_count > DEFAULT_MAX_TOTAL_IMAGES:
            remove_count = total - DEFAULT_MAX_TOTAL_IMAGES

    # Work on a copy of messages/input only when we may mutate.
    effective = dict(data)
    if isinstance(data.get("messages"), list):
        effective["messages"] = copy.deepcopy(data["messages"])
    if isinstance(data.get("input"), list):
        effective["input"] = copy.deepcopy(data["input"])

    refs = _collect_image_refs(effective)
    for img_idx, (container, idx, proto_kind) in enumerate(refs[:remove_count], 1):
        container[idx] = _placeholder_block(proto_kind, img_idx)

    transcoded = 0
    bytes_before = 0
    bytes_after = 0
    if quality is not None:
        for container, idx, _proto_kind in refs[remove_count:]:
            block = container[idx]
            if isinstance(block, dict):
                res = _transcode_block_in_place(
                    block, quality=quality, min_bytes=min_png_transcode_bytes
                )
                if res is not None:
                    transcoded += 1
                    bytes_before += res[0]
                    bytes_after += res[1]

    if remove_count == 0 and transcoded == 0:
        return data, None

    stats = {
        "total_images": total,
        "collapsed_images": remove_count,
        "kept_images": total - remove_count,
        "transcoded_jpeg": transcoded,
        "jpeg_bytes_before": bytes_before,
        "jpeg_bytes_after": bytes_after,
    }
    if window is not None:
        stats["keep_min"], stats["keep_max"] = window
    return effective, stats


__all__ = [
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_KEEP_MAX",
    "DEFAULT_KEEP_MIN",
    "DEFAULT_MAX_TOTAL_IMAGES",
    "apply_image_policy",
    "collapsed_image_count",
    "is_image_limit_error",
    "resolve_image_window",
    "resolve_jpeg_quality",
    "tighten_model_image_cap",
    "transcode_png_b64_to_jpeg",
]
