"""The vendored life-traj viewer stays byte-identical; our builder only embeds it."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "harbor/scripts/life_traj_review"
# life-traj commit 02fd431cd06ec89ad3553719dd5fbd198646b8be (see PROVENANCE.md).
PINNED = {
    "review.template.html": "667d6a43272fe53e",
    "review_extract.py": "7a595f3c14263c13",
}


def _builder():
    spec = importlib.util.spec_from_file_location(
        "build_trial_review", ROOT / "harbor/scripts/build_trial_review.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_vendored_viewer_matches_the_recorded_upstream_commit():
    for name, prefix in PINNED.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest().startswith(prefix), name


def test_embedding_adapter_wraps_the_unmodified_template():
    builder = _builder()
    template = (VENDOR / "review.template.html").read_text(encoding="utf-8")
    html = builder.embed(template.replace("__PAYLOAD__", "{}"))
    # Adapter style follows the template's own style; adapter script runs after
    # the template script, so it can drive `view` and `render`.
    assert html.index('<style id="lifeworld-embed">') > html.index("</style>")
    assert html.rindex('<script id="lifeworld-embed-script">') > html.index("function render()")
    # Removing the adapter returns the template byte for byte.
    restored = html.replace("\n" + builder.EMBED_STYLE, "").replace("\n" + builder.EMBED_SCRIPT, "")
    assert restored == template.replace("__PAYLOAD__", "{}")
    # Standalone (not framed) the adapter is inert.
    assert "if (window.parent === window) return;" in builder.EMBED_SCRIPT


def test_adapter_refuses_an_unexpected_template_shape():
    with pytest.raises(ValueError, match="template layout changed"):
        _builder().embed("<html>no style or scripts</html>")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_jsonl_record_boundaries_preserve_unicode_in_content(tmp_path, newline):
    shard = tmp_path / "delivery/raw_data/mm/part-00000.jsonl"
    shard.parent.mkdir(parents=True)
    rows = [
        {"messages": [{
            "role": "assistant", "content": "before\u0085middle\u2028next\u2029after"
        }]},
        {"messages": [{"role": "assistant", "content": "second"}]},
    ]
    data = newline.join(json.dumps(row, ensure_ascii=False) for row in rows)
    shard.write_bytes((data + newline).encode())
    assert list(_builder().records(tmp_path)) == [
        ("mm", "00000", 1, rows[0]),
        ("mm", "00000", 2, rows[1]),
    ]


def test_jsonl_invalid_record_still_reports_a_parse_error(tmp_path):
    shard = tmp_path / "delivery/raw_data/text/part-00000.jsonl"
    shard.parent.mkdir(parents=True)
    shard.write_text('{"messages":[]\n', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        list(_builder().records(tmp_path))


def _png(tag):
    import base64
    return "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + tag.encode()).decode()


def test_thumbnails_link_to_their_own_original_even_when_one_fails(monkeypatch):
    builder = _builder()

    class FakeExtract:
        thumb = None

        @staticmethod
        def image_urls(content):
            return [b["image_url"]["url"] for b in content or [] if isinstance(b, dict) and b.get("type") == "image_url"]

        @classmethod
        def build(cls, row):
            turns = []
            for message in row["messages"]:
                shots = [{"src": small} for url in cls.image_urls(message.get("content")) if (small := cls.thumb(url))]
                turns.append({"role": message["role"], **({"images": shots} if shots else {})})
            return {"turns": turns}

    urls = [_png("a"), _png("b"), _png("c"), _png("d")]
    row = {"messages": [
        {"role": "tool", "content": [{"type": "image_url", "image_url": {"url": urls[0]}},
                                     {"type": "image_url", "image_url": {"url": urls[1]}}]},
        {"role": "tool", "content": [{"type": "image_url", "image_url": {"url": urls[2]}},
                                     {"type": "image_url", "image_url": {"url": urls[3]}}]},
    ]}
    # Image b cannot be thumbnailed; c and d must still link to c and d.
    FakeExtract.thumb = staticmethod(lambda url: None if url == urls[1] else "thumb:" + url[-4:])
    view, rendered = builder.build_view(FakeExtract, row)
    builder.link_originals(view, rendered, "mm", "00000", 7, )
    hrefs = [s["href"] for t in view["turns"] for s in t.get("images", ())]
    assert hrefs == ["sft-image-mm-00000-7-0.png", "sft-image-mm-00000-7-2.png", "sft-image-mm-00000-7-3.png"]
    assert FakeExtract.thumb(urls[0]).startswith("thumb:")  # original thumb restored
