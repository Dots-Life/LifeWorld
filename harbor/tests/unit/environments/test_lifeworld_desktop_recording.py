import asyncio
import base64
import json
import logging
import struct
import zlib

import pytest
from harbor.environments.cua.cua_client import CuaTransportError

from harbor.environments.lifeworld.desktop_recording import (
    DesktopRecordingConfig,
    DesktopRecordingController,
)


def png():
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0" * 32) * 32))
        + chunk(b"IEND", b"")
    )


class Desktop:
    def __init__(self):
        self.frames = 0
        self.ended = False
        self.source = True

    async def command(self, command, params, **kwargs):
        assert command == "screenshot" and not params
        if self.ended:
            return {"success": False, "error": "Computer session has ended"}
        self.frames += 1
        value = {"success": True, "image_data": base64.b64encode(png()).decode()}
        if self.source:
            value["source"] = {
                "world_time_ns": 1790000000000000000 + self.frames,
                "receipt": self.frames,
            }
        return value


def controller(desktop, path, *, required=True):
    return DesktopRecordingController(
        cua=desktop,
        output_dir=path,
        session_id="private",
        config=DesktopRecordingConfig(enabled=True, required=required),
        logger=logging.getLogger(__name__),
    )


def test_recording_config_rejects_unknown_and_invalid_values():
    for value in ({"bitrate": 12}, {"fps": 0}, {"live_preview_interval_sec": 0.1}):
        with pytest.raises(ValueError):
            DesktopRecordingConfig.from_value(value)
    with pytest.raises(TypeError):
        DesktopRecordingConfig.from_value({"max_width": True})


@pytest.mark.asyncio
async def test_recording_encodes_actual_frames_on_host_after_guest_ends(tmp_path):
    desktop = Desktop()
    recorder = controller(desktop, tmp_path / "desktop")
    await recorder.start()
    desktop.ended = True
    await asyncio.wait_for(recorder._task, 3)
    await recorder.stop()
    manifest = json.loads((tmp_path / "desktop/recording.json").read_text())
    assert manifest["status"] == "complete"
    assert manifest["bytes"] > 0 and manifest["video"] == "recording.mp4"
    assert manifest["source_width"] == manifest["width"] == 32
    assert manifest["duration_seconds"] < 4
    frame = json.loads((tmp_path / "desktop/frames.jsonl").read_text())
    assert frame["world_time_ns"] == 1790000000000000001
    assert frame["receipt"] == 1
    assert desktop.frames == 1
    assert (
        json.loads((tmp_path / "desktop/live.json").read_text())["status"] == "complete"
    )
    await recorder.stop()


@pytest.mark.asyncio
async def test_recording_requires_native_source_receipt(tmp_path):
    desktop = Desktop()
    desktop.source = False
    recorder = controller(desktop, tmp_path / "required")
    with pytest.raises(RuntimeError, match="source receipt"):
        await recorder.start()
    assert (
        json.loads((tmp_path / "required/recording.json").read_text())["status"]
        == "failed"
    )
    optional = controller(desktop, tmp_path / "optional", required=False)
    await optional.start()
    await optional.stop()
    assert (
        json.loads((tmp_path / "optional/recording.json").read_text())["status"]
        == "failed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["transport", "worker"])
async def test_temporary_capture_outage_recovers_and_preserves_gap(tmp_path, fault):
    desktop = Desktop()
    original = desktop.command
    attempts = 0

    async def intermittent(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            if fault == "transport":
                raise CuaTransportError("temporary screenshot connection reset")
            return {
                "success": False,
                "retryable": True,
                "code": "desktop_timeout",
                "error": "temporary screenshot connection reset",
            }
        if attempts == 4:
            desktop.ended = True
        return await original(*args, **kwargs)

    desktop.command = intermittent
    recorder = controller(desktop, tmp_path / "desktop", required=False)
    recorder._config = DesktopRecordingConfig(
        enabled=True, live_preview_interval_sec=0.5
    )
    await recorder.start()
    await asyncio.wait_for(recorder._task, 4)
    await recorder.stop()
    manifest = json.loads((tmp_path / "desktop/recording.json").read_text())
    assert attempts == 4 and manifest["source_frame_count"] == 2
    assert manifest["status"] == "partial" and manifest["bytes"] > 0
    assert manifest["error"] is None
    (gap,) = manifest["capture_gaps"]
    assert gap["attempts"] == 1 and gap["end_offset_sec"] > gap["start_offset_sec"]
    assert gap["end_offset_sec"] == manifest["source_last_frame_offset_sec"]
    assert "connection reset" in gap["error"]
