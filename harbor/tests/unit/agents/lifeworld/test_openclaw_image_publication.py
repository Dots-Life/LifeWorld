"""Native screenshots are immutable receipts, published only when complete."""

import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import threading

import pytest

from harbor.agents.lifeworld.native_input_evidence import NativeInputOriginPending
from harbor.agents.lifeworld.codecs import NativeObservationReader
from harbor_cua.persistent_session import PersistentRuntimeSession


def image_case(tmp_path):
    (tmp_path / "native-host-inputs.jsonl").write_text(
        json.dumps(
            {
                "source": "initial_task",
                "session_id": "root",
                "native_message_id": "initial",
            }
        )
        + "\n"
    )
    observation = NativeObservationReader(tmp_path, "openclaw")
    context = {"sessionKey": "root", "toolCallId": "native-shot"}
    tool = {
        "toolName": "cua-desktop__screenshot",
        "toolCallId": "native-shot",
        "params": {},
    }
    image = {
        "type": "image",
        "mimeType": "image/png",
        "data": base64.b64encode(b"x" * 300_000).decode(),
    }

    def hook(name, event):
        return {
            "method": "openclaw/hook",
            "params": {"name": name, "context": context, "event": event},
        }

    observation.project(hook("before_tool_call", tool))
    end = hook(
        "after_tool_call",
        tool
        | {
            "result": {
                "content": [
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "bytes": len(image["data"]),
                        "omitted": True,
                    }
                ]
            }
        },
    )
    persist = hook(
        "tool_result_persist",
        tool | {"isSynthetic": False, "message": {"content": [image]}},
    )
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.input_logs_dir = tmp_path
    path = (
        tmp_path
        / "native-tool-images"
        / (hashlib.sha256(b"native-shot").hexdigest() + ".json")
    )
    return observation, session, persist, end, image, path


async def test_observer_never_sees_a_partially_written_image_receipt(
    tmp_path, monkeypatch
):
    observation, session, persist, end, image, path = image_case(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original_open, original_fdopen = Path.open, os.fdopen

    class PausedWriter:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def __getattr__(self, key):
            return getattr(self.stream, key)

        def write(self, data):
            entered.set()
            assert release.wait(5), "test did not release screenshot publication"
            return self.stream.write(data)

    def opening(target, mode="r", *args, **kwargs):
        stream = original_open(target, mode, *args, **kwargs)
        return (
            PausedWriter(stream)
            if target.parent == path.parent and any(c in mode for c in "wx")
            else stream
        )

    def fdopening(descriptor, mode="r", *args, **kwargs):
        target = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        stream = original_fdopen(descriptor, mode, *args, **kwargs)
        return (
            PausedWriter(stream)
            if target.parent == path.parent and "w" in mode
            else stream
        )

    monkeypatch.setattr(Path, "open", opening)
    monkeypatch.setattr(os, "fdopen", fdopening)
    writing = asyncio.create_task(
        asyncio.to_thread(lambda: asyncio.run(session._notification(persist, None)))
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        with pytest.raises(NativeInputOriginPending):
            observation.project(end)
        assert not path.exists()
    finally:
        release.set()
        await writing
    assert observation.project(end)[0][1]["output"]["content"] == [image]
    assert list(path.parent.iterdir()) == [path]


async def test_image_receipt_cannot_replace_a_prior_call(tmp_path):
    _, session, persist, _, _, path = image_case(tmp_path)
    await session._notification(persist, None)
    original = path.read_bytes()
    persist["params"]["event"]["message"]["content"][0]["data"] = "changed"
    with pytest.raises(FileExistsError):
        await session._notification(persist, None)
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


async def test_failed_image_fsync_does_not_publish_or_leave_partial_receipt(
    tmp_path, monkeypatch
):
    observation, session, persist, end, _, path = image_case(tmp_path)

    def failure(descriptor):
        raise OSError("fixture storage failure")

    monkeypatch.setattr(os, "fsync", failure)
    with pytest.raises(OSError, match="fixture storage failure"):
        await session._notification(persist, None)
    assert not path.exists()
    assert not list(path.parent.iterdir())
    with pytest.raises(NativeInputOriginPending):
        observation.project(end)
