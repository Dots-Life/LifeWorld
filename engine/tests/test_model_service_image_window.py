"""Unit tests for gateway screenshot JPEG compression & dual-watermark image window (I-3)."""

from __future__ import annotations

import base64
import io

from PIL import Image

from lifeworld.model_service.image_window import (
    DEFAULT_MAX_TOTAL_IMAGES,
    _adaptive_keep_max,
    apply_image_policy,
    collapsed_image_count,
    is_image_limit_error,
    resolve_image_window,
    tighten_model_image_cap,
)


def _make_large_png_b64(seed: int = 0) -> str:
    # Realistic smooth-gradient + slight dither 640x360 image where PNG >> JPEG.
    import random

    rng = random.Random(seed)
    img = Image.new("RGB", (640, 360))
    px = img.load()
    for y in range(360):
        for x in range(640):
            r = min(255, max(0, int(x * 255 / 640) + rng.randint(-6, 6)))
            g = min(255, max(0, int(y * 255 / 360) + rng.randint(-6, 6)))
            b = min(255, max(0, int(((x + y) % 360) * 255 / 360) + rng.randint(-6, 6)))
            px[x, y] = (r, g, b)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_sawtooth_window_preserves_cache_prefix_between_watermarks() -> None:
    # Window (5, 15): 1..15 drop 0; 16 drops 11 (keeps 5); 17 drops 11 (keeps 6)...
    for total in range(1, 16):
        assert collapsed_image_count(total, 5, 15) == 0
    assert collapsed_image_count(16, 5, 15) == 11
    assert collapsed_image_count(17, 5, 15) == 11
    assert collapsed_image_count(26, 5, 15) == 11
    assert collapsed_image_count(27, 5, 15) == 22


def test_apply_image_policy_anthropic_window_and_jpeg_transcode() -> None:
    png_b64 = _make_large_png_b64(7)
    messages = []
    for i in range(60):
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": f"tool-{i}",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": png_b64,
                                },
                            }
                        ],
                    }
                ],
            }
        )
    req = {"model": "test-model", "messages": messages}
    effective, stats = apply_image_policy(
        req, keep_min=5, keep_max=15, jpeg_quality=85, min_png_transcode_bytes=1024
    )
    assert stats is not None
    assert stats["total_images"] == 60
    assert stats["kept_images"] <= 15
    assert stats["kept_images"] <= DEFAULT_MAX_TOTAL_IMAGES
    assert stats["collapsed_images"] == 60 - stats["kept_images"]
    assert stats["transcoded_jpeg"] == stats["kept_images"]
    assert stats["jpeg_bytes_after"] < stats["jpeg_bytes_before"]

    # First message's image was replaced with compact text placeholder.
    first_block = effective["messages"][0]["content"][0]["content"][0]
    assert first_block["type"] == "text"
    assert "Image omitted" in first_block["text"]

    # Last message's image is valid JPEG with matching media_type.
    last_block = effective["messages"][-1]["content"][0]["content"][0]
    assert last_block["type"] == "image"
    assert last_block["source"]["media_type"] == "image/jpeg"
    raw = base64.b64decode(last_block["source"]["data"])
    assert raw.startswith(b"\xff\xd8\xff")


def test_apply_image_policy_openai_chat_and_responses() -> None:
    png_b64 = _make_large_png_b64(3)
    data_uri = f"data:image/png;base64,{png_b64}"

    chat_req = {
        "model": "gpt-test",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": data_uri}}],
            }
            for _ in range(8)
        ],
    }
    chat_eff, chat_stats = apply_image_policy(
        chat_req, keep_min=2, keep_max=4, jpeg_quality=85, min_png_transcode_bytes=1024
    )
    assert chat_stats is not None
    assert chat_stats["kept_images"] <= 4
    last_url = chat_eff["messages"][-1]["content"][0]["image_url"]["url"]
    assert last_url.startswith("data:image/jpeg;base64,")

    resp_req = {
        "model": "codex-test",
        "input": [
            {
                "type": "function_call_output",
                "call_id": f"c-{i}",
                "output": [{"type": "input_image", "image_url": data_uri}],
            }
            for i in range(6)
        ],
    }
    resp_eff, resp_stats = apply_image_policy(
        resp_req, keep_min=2, keep_max=3, jpeg_quality=85, min_png_transcode_bytes=1024
    )
    assert resp_stats is not None
    assert resp_eff["input"][0]["output"][0]["type"] == "input_text"
    assert resp_eff["input"][-1]["output"][0]["image_url"].startswith(
        "data:image/jpeg;base64,"
    )


def test_adaptive_image_cap_tightens_on_image_limit_error() -> None:
    _adaptive_keep_max.pop("m-limit", None)
    assert is_image_limit_error(
        RuntimeError("Exceeded maximum number of images (50) allowed in the request")
    )
    cap1 = tighten_model_image_cap("m-limit")
    assert cap1 == 7
    assert resolve_image_window("m-limit") == (5, 7)
    cap2 = tighten_model_image_cap("m-limit")
    assert cap2 == 3
    assert resolve_image_window("m-limit") == (3, 3)
    _adaptive_keep_max.pop("m-limit", None)
