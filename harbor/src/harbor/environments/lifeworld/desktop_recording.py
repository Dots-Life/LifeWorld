from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import hashlib
import json
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from harbor.environments.cua.cua_client import CuaTransportError


class CaptureGap(TypedDict):
    start_offset_sec: float
    end_offset_sec: float | None
    attempts: int
    error: str


class CaptureUnavailable(RuntimeError):
    """A read-only worker was reaped; the next sample may obtain a fresh frame."""


@dataclass(frozen=True)
class DesktopRecordingConfig:
    enabled: bool = False
    required: bool = False
    fps: int = 6
    max_width: int = 1280
    crf: int = 30
    stop_timeout_sec: int = 30
    terminal_panel: bool = True
    terminal_width: int = 720
    terminal_columns: int = 82
    terminal_rows: int = 32
    composition_timeout_sec: int = 1800
    live_preview_interval_sec: float = 2.0

    @classmethod
    def from_value(cls, value: Any) -> DesktopRecordingConfig:
        if value is None:
            return cls()
        if isinstance(value, bool):
            return cls(enabled=value)
        if not isinstance(value, dict):
            raise TypeError("desktop_recording must be a boolean or object")
        unknown = set(value).difference(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(
                "unknown desktop_recording option(s): " + ", ".join(sorted(unknown))
            )
        config = cls(**value)
        config._validate()
        return config

    def _validate(self) -> None:
        for name in ("enabled", "required", "terminal_panel"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"desktop_recording.{name} must be a boolean")
        for name in (
            "fps",
            "max_width",
            "crf",
            "stop_timeout_sec",
            "terminal_width",
            "terminal_columns",
            "terminal_rows",
            "composition_timeout_sec",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"desktop_recording.{name} must be an integer")
        preview_interval = self.live_preview_interval_sec
        if not isinstance(preview_interval, (int, float)) or isinstance(
            preview_interval, bool
        ):
            raise TypeError(
                "desktop_recording.live_preview_interval_sec must be a number"
            )
        if not 0.5 <= preview_interval <= 30:
            raise ValueError(
                "desktop_recording.live_preview_interval_sec must be between 0.5 and 30"
            )
        if not 1 <= self.fps <= 30:
            raise ValueError("desktop_recording.fps must be between 1 and 30")
        if not 320 <= self.max_width <= 3840:
            raise ValueError("desktop_recording.max_width must be between 320 and 3840")
        if not 0 <= self.crf <= 51:
            raise ValueError("desktop_recording.crf must be between 0 and 51")
        if not 5 <= self.stop_timeout_sec <= 120:
            raise ValueError(
                "desktop_recording.stop_timeout_sec must be between 5 and 120"
            )
        if not 320 <= self.terminal_width <= 1920:
            raise ValueError(
                "desktop_recording.terminal_width must be between 320 and 1920"
            )
        if not 40 <= self.terminal_columns <= 200:
            raise ValueError(
                "desktop_recording.terminal_columns must be between 40 and 200"
            )
        if not 12 <= self.terminal_rows <= 80:
            raise ValueError(
                "desktop_recording.terminal_rows must be between 12 and 80"
            )
        if not 30 <= self.composition_timeout_sec <= 7200:
            raise ValueError(
                "desktop_recording.composition_timeout_sec must be between 30 and 7200"
            )


class DesktopRecordingController:
    """Sample the native desktop; encode and budget entirely on the host."""

    def __init__(self, *, cua, output_dir, session_id, config, logger):
        self._cua, self._output_dir = cua, Path(output_dir)
        self._config, self._logger = config, logger
        self._frames = []
        self._task = None
        self._started_at = None
        self._started_monotonic = None
        self._error = None
        self._closed = False
        self._duration = None
        self._width = self._height = None
        self._capture_duration = 0.0
        self._capture_gaps: list[CaptureGap] = []
        self._pending_gap: CaptureGap | None = None

    def _json(self, name, value):
        path = self._output_dir / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(path)

    @staticmethod
    def _video_digest(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def _manifest(self, status):
        assert self._started_at is not None
        video = self._output_dir / "recording.mp4"
        duration = self._duration
        self._json(
            "recording.json",
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": status,
                "backend": "native-desktop-sampling",
                "started_at": self._started_at.isoformat(),
                "finished_at": datetime.now(UTC).isoformat() if self._closed else None,
                "duration_seconds": duration,
                "source_width": self._width,
                "source_height": self._height,
                "width": min(self._config.max_width, self._width)
                if self._width
                else None,
                "height": 2
                * round(self._height * min(1, self._config.max_width / self._width) / 2)
                if self._width and self._height is not None
                else None,
                "fps": self._config.fps,
                "codec": "h264",
                "video": video.name if video.exists() else None,
                "poster": "poster.png" if self._frames else None,
                "live_preview": "live.png" if self._frames else None,
                "live_preview_manifest": "live.json" if self._frames else None,
                "bytes": video.stat().st_size if video.exists() else 0,
                "sha256": self._video_digest(video) if video.exists() else None,
                "error": self._error,
                "capture_gaps": self._capture_gaps,
                "source_frame_count": len(self._frames),
                "source_last_frame_offset_sec": self._frames[-1]["host_offset_sec"]
                if self._frames
                else None,
                "config": asdict(self._config),
            },
        )

    async def _save_manifest(self, status):
        # File hashing and shared-storage writes must not block all trials.
        # Join a started write before propagating cancellation, so an older
        # recording manifest cannot overwrite the terminal one later.
        task = asyncio.create_task(asyncio.to_thread(self._manifest, status))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _capture(self):
        assert self._started_monotonic is not None
        started = time.monotonic()
        value = await self._cua.command(
            "screenshot", {}, timeout_sec=330, retry_transport=False
        )
        self._capture_duration = time.monotonic() - started
        if value.get("success") is False:
            if value.get("error") == "Computer session has ended":
                return False
            if (
                value.get("retryable") is True
                and value.get("code") == "desktop_timeout"
            ):
                raise CaptureUnavailable(value.get("error", "desktop sample timed out"))
            raise RuntimeError("native desktop capture failed")
        source = value.get("source")
        if (
            type(source) is not dict
            or set(source) != {"world_time_ns", "receipt"}
            or type(source["world_time_ns"]) is not int
            or source["world_time_ns"] < 0
        ):
            raise RuntimeError("native desktop capture omitted its source receipt")
        data = base64.b64decode(value["image_data"], validate=True)
        if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) < 24:
            raise RuntimeError("native desktop returned an invalid PNG")
        import struct

        width, height = struct.unpack(">II", data[16:24])
        if self._width is not None and (width, height) != (self._width, self._height):
            raise RuntimeError("desktop dimensions changed while recording")
        self._width, self._height = width, height
        name = f"frames/{len(self._frames):08d}.png"
        (self._output_dir / name).write_bytes(data)
        frame = {
            "file": name,
            "host_offset_sec": time.monotonic() - self._started_monotonic,
            "capture_host_sec": self._capture_duration,
            **source,
        }
        if self._frames and source["world_time_ns"] < self._frames[-1]["world_time_ns"]:
            raise RuntimeError("desktop source time moved backwards")
        self._frames.append(frame)
        if self._pending_gap is not None:
            self._pending_gap["end_offset_sec"] = frame["host_offset_sec"]
            self._pending_gap = None
        with (self._output_dir / "frames.jsonl").open("a") as stream:
            stream.write(json.dumps(frame) + "\n")
        if len(self._frames) == 1:
            (self._output_dir / "poster.png").write_bytes(data)
        temporary = self._output_dir / "live.png.tmp"
        temporary.write_bytes(data)
        temporary.replace(self._output_dir / "live.png")
        self._json(
            "live.json",
            {
                "schema_id": "lifeworld.desktop-live-preview",
                "status": "recording",
                "updated_at": datetime.now(UTC).isoformat(),
                "image": "live.png",
                "source_width": width,
                "source_height": height,
                "source": source,
                "error": None,
            },
        )
        return True

    async def start(self):
        if not self._config.enabled:
            return
        if self._started_at is not None:
            raise RuntimeError("desktop recording cannot start twice")
        (self._output_dir / "frames").mkdir(parents=True, exist_ok=False)
        self._started_at, self._started_monotonic = datetime.now(UTC), time.monotonic()
        try:
            if not await self._capture():
                raise RuntimeError("native session ended before recording started")
        except Exception as error:
            self._error = str(error)
            await self._save_manifest("failed")
            if self._config.required:
                raise
            return
        await self._save_manifest("recording")

        async def sample():
            try:
                while True:
                    # Recording is an observer, not a continuous CPU load in
                    # the simulated computer. Back off when capture is slow;
                    # VFR output retains actual frame times and full pixels.
                    await asyncio.sleep(
                        min(
                            30,
                            max(
                                1 / self._config.fps,
                                self._config.live_preview_interval_sec,
                                self._capture_duration,
                            ),
                        )
                    )
                    try:
                        if not await self._capture():
                            return
                    except (CuaTransportError, CaptureUnavailable) as error:
                        # Screenshots are observations. A temporary transport
                        # failure must not permanently retire recording; a
                        # later sample has its own actual source receipt.
                        if self._pending_gap is None:
                            self._pending_gap = {
                                "start_offset_sec": self._frames[-1]["host_offset_sec"],
                                "end_offset_sec": None,
                                "attempts": 0,
                                "error": str(error),
                            }
                            self._capture_gaps.append(self._pending_gap)
                        self._pending_gap["attempts"] += 1
                        await self._save_manifest("recording")
                        live = json.loads((self._output_dir / "live.json").read_text())
                        live.update(status="delayed", error=str(error))
                        self._json("live.json", live)
                        self._logger.debug("Desktop sample delayed: %s", error)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._error = str(error)
                await self._save_manifest("failed")

        self._task = asyncio.create_task(sample())

    async def stop(self):
        if self._started_at is None or self._closed:
            return
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        assert self._started_monotonic is not None
        end = time.monotonic() - self._started_monotonic
        self._duration = end
        if self._pending_gap is not None:
            self._pending_gap["end_offset_sec"] = end
        if not self._frames:
            await self._save_manifest("failed")
            return
        live = json.loads((self._output_dir / "live.json").read_text())
        status = "partial" if self._error or self._capture_gaps else "complete"
        live.update(status=status, error=self._error)
        self._json("live.json", live)
        rows = []
        for index, frame in enumerate(self._frames):
            next_time = (
                self._frames[index + 1]["host_offset_sec"]
                if index + 1 < len(self._frames)
                else end
            )
            start = frame["host_offset_sec"] if index else 0
            rows.extend(
                [
                    f"file '{frame['file']}'",
                    f"duration {max(0.001, next_time - start):.9f}",
                ]
            )
        if self._frames:
            rows.append(f"file '{self._frames[-1]['file']}'")
        concat = self._output_dir / "frames.concat"
        await asyncio.to_thread(concat.write_text, "\n".join(rows) + "\n")
        video = self._output_dir / "recording.mp4"
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "1",
            "-i",
            str(concat),
            "-vf",
            f"scale='min({self._config.max_width},iw)':-2",
            "-vsync",
            "vfr",
            "-c:v",
            "libx264",
            "-crf",
            str(self._config.crf),
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(video),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(self._config.composition_timeout_sec):
                _, error = await process.communicate()
            if process.returncode:
                raise RuntimeError(
                    "native recording encode failed: "
                    + error.decode(errors="replace")[-300:]
                )
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            self._error = self._error or "native recording encode failed"
            await self._save_manifest("failed")
            if self._config.required:
                raise
            return
        await self._save_manifest(status)
        if self._error and self._config.required:
            raise RuntimeError(self._error)
