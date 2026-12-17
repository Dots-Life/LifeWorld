import base64
from copy import deepcopy
import json
import os
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image

from harbor_cua.participant_files import ParticipantFileEvidenceUnavailable
from harbor_cua.participant_observations import (
    MAX_OBSERVATION_TEXT_BYTES,
    MAX_OBSERVATION_TEXT_CHARS,
    observation_content,
)


def observation(shape="direct"):
    stream = BytesIO()
    Image.new("RGB", (20, 10), "blue").save(stream, format="JPEG")
    image = stream.getvalue()
    file = {
        "filename": "original.jpg",
        "mime": "image/jpeg",
        "sha256": sha256(image).hexdigest(),
        "image_content_base64": base64.b64encode(image).decode(),
        "note": "历史照片；当前交接尚未发生。",
    }
    value = {
        "当前事项": "本人核查",
        "context": {
            "current_trigger": {"payload": {"message": "仅核对，不授予付款权限。"}},
            "visible_observations": {
                "packages": {
                    "own-original": {
                        "读取时间": "2026-11-09T09:26:19+08:00",
                        "内容": file,
                    },
                    "plain": {
                        "读取时间": "2026-11-09T09:26:19+08:00",
                        "内容": "未付款。",
                    },
                }
            },
        },
    }
    if shape == "array":
        image_file = deepcopy(file)
        image_file["content_base64"] = image_file.pop("image_content_base64")
        image_file.pop("sha256")
        value["context"]["visible_observations"]["packages"]["own-original"]["内容"] = {
            "original_image": [image_file],
            "order_status": "仅有历史照片，没有当前签收。",
        }
    return value, image


def test_authorized_observation_keeps_original_pixels_and_all_other_facts():
    value, image = observation()
    original = json.dumps(value, ensure_ascii=False)
    blocks = observation_content(original, supports_vision=True)
    assert [block["type"] for block in blocks] == ["text", "text", "image"]
    reconstructed = json.loads(blocks[0]["text"])
    file = reconstructed["context"]["visible_observations"]["packages"]["own-original"][
        "内容"
    ]
    assert base64.b64decode(blocks[2]["source"]["data"]) == image
    assert blocks[2]["source"]["media_type"] == "image/jpeg"
    del file["图像内容"]
    file["image_content_base64"] = blocks[2]["source"]["data"]
    assert reconstructed == value
    assert json.dumps(value, ensure_ascii=False) == original


@pytest.mark.parametrize(
    "text",
    [
        "ordinary prose",
        '{"message":"unchanged"}',
        '{"context":{"visible_observations":{"packages":{}}}}',
    ],
)
def test_plain_inputs_are_byte_for_byte_unchanged(text):
    assert observation_content(text, supports_vision=False) == text


def test_image_shaped_untrusted_trigger_remains_text():
    value, _ = observation()
    image = value["context"]["visible_observations"]["packages"].pop("own-original")
    value["context"]["current_trigger"]["payload"]["message"] = image
    text = json.dumps(value)
    assert observation_content(text, supports_vision=True) == text


def test_image_array_preserves_every_pixel_and_all_non_image_fields():
    value, image = observation("array")
    file = value["context"]["visible_observations"]["packages"]["own-original"]["内容"]
    second = deepcopy(file["original_image"][0])
    second.update(
        filename="another-original.jpg",
        sha256=sha256(image).hexdigest(),
        图像内容="原有说明不得覆盖",
    )
    file["original_image"].append(second)
    original = deepcopy(value)
    blocks = observation_content(json.dumps(value), supports_vision=True)
    assert [b["type"] for b in blocks] == ["text", "text", "image", "text", "image"]
    reconstructed = json.loads(blocks[0]["text"])
    files = reconstructed["context"]["visible_observations"]["packages"][
        "own-original"
    ]["内容"]["original_image"]
    for index, entry in enumerate(files):
        source = blocks[2 + index * 2]["source"]
        assert base64.b64decode(source["data"]) == image
        assert source["media_type"] == "image/jpeg"
        assert sha256(image).hexdigest() in blocks[1 + index * 2]["text"]
        assert "content_base64" not in entry
        if index == 0:
            del entry["图像内容"]
        else:
            assert entry["图像内容"] == "原有说明不得覆盖"
        entry["content_base64"] = source["data"]
    assert reconstructed == original
    assert value == original


@pytest.mark.parametrize(
    "location", ["trigger", "ordinary_result", "nested_package_prose"]
)
def test_array_outside_authorized_image_result_is_not_interpreted(location):
    value, _ = observation("array")
    package = value["context"]["visible_observations"]["packages"].pop("own-original")
    if location == "trigger":
        value["context"]["current_trigger"]["payload"]["message"] = package
    elif location == "ordinary_result":
        value["other_result"] = package
    else:
        value["context"]["visible_observations"]["packages"]["plain"]["内容"] = {
            "quoted_user_message": package["内容"]
        }
    text = json.dumps(value)
    assert observation_content(text, supports_vision=True) == text


@pytest.mark.parametrize("shape", ["direct", "array"])
@pytest.mark.parametrize("missing", ["filename", "mime", "payload", "read_time"])
def test_declared_image_missing_required_fields_fails_explicitly(shape, missing):
    value, _ = observation(shape)
    observation_row = value["context"]["visible_observations"]["packages"][
        "own-original"
    ]
    file = observation_row["内容"]
    if shape == "array":
        file = file["original_image"][0]
    if missing == "read_time":
        observation_row.pop("读取时间")
    else:
        key = (
            ("image_content_base64" if shape == "direct" else "content_base64")
            if missing == "payload"
            else missing
        )
        file.pop(key)
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="observation_image"):
        observation_content(json.dumps(value), supports_vision=True)


@pytest.mark.parametrize("images", [None, "not an image list", {}, [None], [{}]])
def test_malformed_image_array_fails_explicitly(images):
    value, _ = observation("array")
    value["context"]["visible_observations"]["packages"]["own-original"]["内容"][
        "original_image"
    ] = images
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="observation_image"):
        observation_content(json.dumps(value), supports_vision=True)


def test_empty_declared_image_list_keeps_text_without_inventing_media():
    value, _ = observation("array")
    value["context"]["visible_observations"]["packages"]["own-original"]["内容"][
        "original_image"
    ] = []
    text = json.dumps(value)
    assert observation_content(text, supports_vision=False) == text


@pytest.mark.parametrize(
    "problem,expected",
    [
        ("capability", "visual_capability_not_declared"),
        ("base64", "invalid_observation_image_bytes"),
        ("digest", "observation_image_identity_mismatch"),
        ("mime", "observation_image_identity_mismatch"),
    ],
)
@pytest.mark.parametrize("shape", ["direct", "array"])
def test_invalid_or_unsupported_images_never_silently_become_facts(
    problem, expected, shape
):
    value, _ = observation(shape)
    file = value["context"]["visible_observations"]["packages"]["own-original"]["内容"]
    if shape == "array":
        file = file["original_image"][0]
    if problem == "base64":
        file["image_content_base64" if shape == "direct" else "content_base64"] = (
            "not-base64!"
        )
    if problem == "digest":
        file["sha256"] = "0" * 64
    if problem == "mime":
        file["mime"] = "image/png"
    with pytest.raises(ParticipantFileEvidenceUnavailable, match=expected):
        observation_content(json.dumps(value), supports_vision=problem != "capability")


def text_observation(raw, mime="text/plain", *, filename="original.txt"):
    value, _ = observation("array")
    file = {
        "filename": filename,
        "mime": mime,
        "sha256": sha256(raw).hexdigest(),
        "content_base64": base64.b64encode(raw).decode(),
        "note": "附件是已有材料，尚未批准付款。",
    }
    value["context"]["visible_observations"]["packages"]["own-original"]["内容"][
        "original_image"
    ] = [file]
    return value, file


@pytest.mark.parametrize(
    "mime,raw",
    [
        ("text/plain", "原稿\r\n未签署\t未付款\u0085下一行\ufeff".encode()),
        ("text/csv; charset=utf-8", '编号,标签\r\n31,"原始,标注"\r\n'.encode()),
        ("text/markdown", "# 原稿\n未经本人批准".encode()),
        ("text/plain; charset=us-ascii", b"original\r\nunsigned"),
        ("text/plain", b""),
    ],
)
def test_text_attachment_keeps_complete_original_and_context_without_vision(mime, raw):
    value, file = text_observation(raw, mime)
    file["文本内容"] = "保留已有说明，不能据此替换真实字节。"
    original = deepcopy(value)
    blocks = observation_content(json.dumps(value), supports_vision=False)
    assert [block["type"] for block in blocks] == ["text", "text"]
    assert blocks[1]["text"].endswith("\n" + raw.decode("utf-8"))
    assert sha256(raw).hexdigest() in blocks[1]["text"]
    assert "2026-11-09T09:26:19+08:00" in blocks[1]["text"]
    reconstructed = json.loads(blocks[0]["text"])
    restored = reconstructed["context"]["visible_observations"]["packages"][
        "own-original"
    ]["内容"]["original_image"][0]
    assert "content_base64" not in restored
    restored["content_base64"] = file["content_base64"]
    assert reconstructed == original
    assert value == original


def test_mixed_text_and_images_keep_file_order_and_independent_image_numbers():
    value, image = observation("array")
    files = value["context"]["visible_observations"]["packages"]["own-original"][
        "内容"
    ]["original_image"]
    _, text = text_observation("完整原稿".encode(), filename="misleading.jpg")
    _, csv = text_observation(b"id,label\n31,original\n", "text/csv")
    files[:] = [text, files[0], csv, deepcopy(files[0])]
    files[-1]["filename"] = "second.jpg"
    blocks = observation_content(json.dumps(value), supports_vision=True)
    assert [block["type"] for block in blocks] == [
        "text",
        "text",
        "text",
        "image",
        "text",
        "text",
        "image",
    ]
    assert blocks[1]["text"].endswith("完整原稿")
    assert blocks[2]["text"].startswith("附图 1：")
    assert blocks[4]["text"].endswith("id,label\n31,original\n")
    assert blocks[5]["text"].startswith("附图 2：")
    for index in [3, 6]:
        assert base64.b64decode(blocks[index]["source"]["data"]) == image


@pytest.mark.parametrize(
    "raw",
    [b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF89a", b"%PDF-1.7", b"PK\x03\x04"],
)
def test_declared_text_cannot_disguise_a_binary_file(raw):
    value, _ = text_observation(raw)
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="text_mime_mismatch"):
        observation_content(json.dumps(value), supports_vision=False)


@pytest.mark.parametrize(
    "mime,raw,error",
    [
        ("text/plain", b"\xffbad", "invalid_observation_text_bytes"),
        ("text/plain", b"binary\x00payload", "invalid_observation_text_bytes"),
        (
            "text/plain; charset=us-ascii",
            "中文".encode(),
            "invalid_observation_text_bytes",
        ),
        ("text/plain; charset=utf-16", b"data", "text_encoding_unsupported"),
        ("text/plain; charset=unknown", b"data", "text_encoding_unsupported"),
        ("text/plain; charset=", b"data", "text_encoding_unsupported"),
        (
            "text/plain; charset=utf-8; charset=ascii",
            b"data",
            "text_encoding_unsupported",
        ),
        ("application/octet-stream", b"data", "unsupported_observation_file_mime"),
        ("image/png", b"plain text", "invalid_observation_image_bytes"),
    ],
)
def test_invalid_or_unsupported_file_types_fail_without_fallback(mime, raw, error):
    value, _ = text_observation(raw, mime)
    with pytest.raises(ParticipantFileEvidenceUnavailable, match=error):
        observation_content(json.dumps(value), supports_vision=True)


@pytest.mark.parametrize("problem", ["base64", "digest", "char_limit", "byte_limit"])
def test_invalid_or_oversized_text_is_never_dropped_or_truncated(problem):
    value, file = text_observation(b"original")
    error = "observation_text"
    if problem == "base64":
        file["content_base64"] = "not-base64!"
    elif problem == "digest":
        file["sha256"] = "0" * 64
    else:
        size = (
            MAX_OBSERVATION_TEXT_CHARS
            if problem == "char_limit"
            else MAX_OBSERVATION_TEXT_BYTES
        )
        value, file = text_observation(b"x" * (size + 1))
        error = "observation_text_limit"
    with pytest.raises(ParticipantFileEvidenceUnavailable, match=error):
        observation_content(json.dumps(value), supports_vision=False)


def test_text_at_character_limit_is_delivered_in_full():
    raw = "字".encode() * MAX_OBSERVATION_TEXT_CHARS
    value, _ = text_observation(raw)
    blocks = observation_content(json.dumps(value), supports_vision=False)
    assert blocks[1]["text"].endswith(raw.decode())


def test_direct_jpeg_content_base64_contract_preserves_original_bytes():
    value, image = observation()
    file = value["context"]["visible_observations"]["packages"]["own-original"]["内容"]
    file["content_base64"] = file.pop("image_content_base64")
    blocks = observation_content(json.dumps(value), supports_vision=True)
    assert base64.b64decode(blocks[-1]["source"]["data"]) == image
    assert "content_base64" not in blocks[0]["text"]


def test_ambiguous_direct_payload_is_rejected_instead_of_selecting_one():
    value, _ = observation()
    file = value["context"]["visible_observations"]["packages"]["own-original"]["内容"]
    file["content_base64"] = file["image_content_base64"]
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="payload_fields"):
        observation_content(json.dumps(value), supports_vision=True)


def test_json_original_whitespace_numbers_and_duplicate_keys_are_preserved():
    raw = b'{ "count": 1.00, "count": 2, "signed": false }\r\n'
    value, _ = text_observation(raw, "application/json")
    blocks = observation_content(json.dumps(value), supports_vision=False)
    assert blocks[1]["text"].endswith("\n" + raw.decode())


@pytest.mark.parametrize("raw", [b'{"n":NaN}', b'{"n":Infinity}', b"{bad}", b"plain"])
def test_json_requires_valid_declared_bytes(raw):
    value, _ = text_observation(raw, "application/json")
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="json_bytes"):
        observation_content(json.dumps(value), supports_vision=False)


def test_svg_renders_all_pixels_and_keeps_full_source():
    raw = b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"><rect width="32" height="16" fill="#00ff00"/></svg>'
    value, _ = text_observation(raw, "image/svg+xml", filename="receipt.svg")
    blocks = observation_content(json.dumps(value), supports_vision=True)
    assert raw.decode() in blocks[1]["text"]
    assert sha256(raw).hexdigest() in blocks[1]["text"]
    image = Image.open(BytesIO(base64.b64decode(blocks[2]["source"]["data"])))
    assert image.size == (32, 16)
    assert image.convert("RGB").getpixel((10, 10)) == (0, 255, 0)


@pytest.mark.parametrize(
    "body",
    [
        '<image href="file:///etc/passwd"/>',
        '<image href="https://example.invalid/image.png"/>',
        '<style>@import "https://example.invalid/a.css";</style>',
        '<rect fill="url(https://example.invalid/a.svg)"/>',
        '<script>fetch("https://example.invalid")</script>',
        "<foreignObject/>",
        '<rect onclick="run()"/>',
    ],
)
def test_svg_external_resources_and_active_content_never_reach_renderer(
    body, monkeypatch
):
    import harbor_cua.participant_observations as observations

    monkeypatch.setattr(
        observations, "svg_image", lambda *_: pytest.fail("unsafe render")
    )
    raw = ('<svg xmlns="http://www.w3.org/2000/svg">' + body + "</svg>").encode()
    value, _ = text_observation(raw, "image/svg+xml")
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="observation_svg"):
        observation_content(json.dumps(value), supports_vision=True)


def test_pdf_renders_every_page_with_original_source_digest():
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=36)
    writer.add_blank_page(width=36, height=72)
    output = BytesIO()
    writer.write(output)
    raw = output.getvalue()
    value, _ = text_observation(raw, "application/pdf", filename="receipt.pdf")
    blocks = observation_content(json.dumps(value), supports_vision=True)
    assert sha256(raw).hexdigest() in blocks[1]["text"]
    images = [
        Image.open(BytesIO(base64.b64decode(block["source"]["data"])))
        for block in blocks
        if block["type"] == "image"
    ]
    assert [image.size for image in images] == [(144, 72), (72, 144)]


def test_pdf_excess_pages_are_explicit_failure_without_partial_view():
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(9):
        writer.add_blank_page(width=72, height=72)
    output = BytesIO()
    writer.write(output)
    value, _ = text_observation(output.getvalue(), "application/pdf")
    with pytest.raises(ParticipantFileEvidenceUnavailable, match="pdf_page_limit"):
        observation_content(json.dumps(value), supports_vision=True)


def test_aggregate_image_limit_is_enforced_even_for_small_individual_files():
    value, _ = observation("array")
    files = value["context"]["visible_observations"]["packages"]["own-original"][
        "内容"
    ]["original_image"]
    files *= 9
    with pytest.raises(
        ParticipantFileEvidenceUnavailable, match="visual_content_limit"
    ):
        observation_content(json.dumps(value), supports_vision=True)


@pytest.mark.asyncio
async def test_document_rendering_does_not_block_cancellation_or_start_late_model(
    monkeypatch,
):
    import asyncio
    import threading
    import harbor_cua.engine_participant as module

    started, release = threading.Event(), threading.Event()

    def decode(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return "decoded"

    monkeypatch.setattr(module, "observation_content", decode)
    monkeypatch.setattr(
        module,
        "ClaudeParticipantSession",
        lambda *_: pytest.fail("cancelled renderer must not start model"),
    )
    participant = object.__new__(module.EngineParticipant)
    participant.resumable = False
    participant.supports_vision = True
    task = asyncio.create_task(
        participant._phase(None, "original", "turn", record=None)
    )
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape", ["direct", "array", "mixed", "text", "json", "svg", "pdf"]
)
async def test_native_actor_sends_observed_file_as_pixels_without_world_operations(
    tmp_path,
    shape,
):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires an explicit native Claude executable")
    from native_model_fixture import FixtureModel
    from harbor_cua.engine_participant import EngineParticipant

    value, original = observation("array" if shape == "mixed" else shape)
    text_file = "原稿原文：仍未签署。\r\n编号,标注\n31,原始\n"
    if shape in {"mixed", "text"}:
        text_value, file = text_observation(text_file.encode(), "text/csv")
        if shape == "text":
            value = text_value
        else:
            value["context"]["visible_observations"]["packages"]["own-original"][
                "内容"
            ]["original_image"].append(file)
    elif shape == "json":
        text_file = '{ "signed": false, "amount": 1.00 }\r\n'
        value, _ = text_observation(text_file.encode(), "application/json")
    elif shape == "svg":
        text_file = '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="12"><rect width="24" height="12" fill="blue"/></svg>'
        value, _ = text_observation(text_file.encode(), "image/svg+xml")
    elif shape == "pdf":
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=24, height=12)
        buffer = BytesIO()
        writer.write(buffer)
        value, _ = text_observation(buffer.getvalue(), "application/pdf")
    provider = FixtureModel([("end_turn", {"type": "text", "text": "仅核对原图。"})])

    async def execute(*args):
        pytest.fail("a read-only image turn must not execute a world action")

    async def record(*args):
        pass

    try:
        async with EngineParticipant(
            session_id=str(uuid4()),
            root=tmp_path,
            system="仅阅读本人的已有资料。",
            definitions=[],
            model="fixture-model",
            base_url=provider.url,
            token="explicit-local-fixture",
            execute=execute,
            cli_path=cli,
            actor_id="principal:resident",
            model_settings={
                "context_window": 200000,
                "max_output_tokens": 8192,
                "supports_vision": shape not in {"text", "json"},
                "thinking": None,
            },
        ) as participant:
            result = await participant.turn(
                str(uuid4()), json.dumps(value), record=record
            )
        assert result["text"] == "仅核对原图。"
        assert len(provider.calls) == 1 and not provider.errors
        blocks = [
            block
            for message in provider.calls[0]["messages"]
            for block in message["content"]
        ]
        images = [block for block in blocks if block["type"] == "image"]
        assert len(images) == (0 if shape in {"text", "json"} else 1)
        if images and shape not in {"svg", "pdf"}:
            assert base64.b64decode(images[0]["source"]["data"]) == original
        elif images:
            image = Image.open(BytesIO(base64.b64decode(images[0]["source"]["data"])))
            assert image.size == ((24, 12) if shape == "svg" else (48, 24))
        text = "".join(block["text"] for block in blocks if block["type"] == "text")
        assert "image_content_base64" not in text
        assert "content_base64" not in text
        assert "未付款。" in text
        if shape in {"mixed", "text", "json", "svg"}:
            assert text_file in text
    finally:
        provider.close()
