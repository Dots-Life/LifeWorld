"""Trials on this machine: index, summaries and the trial detail page.

A trial is a directory under ``trials_dir`` that has ``config.json`` (written
at launch). Retry attempts live in ``<trial>/attempts/attempt-NNN`` and are
shown as the trial's latest attempt. The detail page is rendered by the World
Engine's trajectory renderer (``engine/scripts/visualize_lifeworld_runs.py``).
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def load_renderer(engine_root: Path):
    path = engine_root / "scripts/visualize_lifeworld_runs.py"
    spec = importlib.util.spec_from_file_location("lifeworld_trial_renderer", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Trajectory renderer not found: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TrialStore:
    def __init__(self, trials_dir: Path, engine_root: Path, *, scan_ttl_sec: float = 2.0):
        self.root = Path(trials_dir).resolve()
        self.renderer = load_renderer(Path(engine_root))
        self._paths: dict[str, Path] = {}
        self._lock = threading.Lock()
        self._scan_ttl_sec = max(0.0, float(scan_ttl_sec))
        self._last_scan_monotonic: float = 0.0

    @staticmethod
    def identifier(path: Path) -> str:
        return hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:24]

    def invalidate(self) -> None:
        with self._lock:
            self._last_scan_monotonic = 0.0

    def scan(self, *, force: bool = False) -> dict[str, Path]:
        import time

        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._last_scan_monotonic > 0.0
                and (now - self._last_scan_monotonic) < self._scan_ttl_sec
            ):
                return dict(self._paths)
        found = {}
        if self.root.is_dir():
            for config in self.root.rglob("config.json"):
                trial = config.parent
                if "attempts" in trial.relative_to(self.root).parts:
                    continue
                if not (trial / "agent").is_dir() and not (trial / "result.json").is_file():
                    continue
                found[self.identifier(trial)] = trial
        with self._lock:
            self._paths = found
            self._last_scan_monotonic = time.monotonic()
        return dict(found)

    def latest_attempt(self, trial: Path) -> Path:
        attempts = sorted((trial / "attempts").glob("attempt-*")) if (trial / "attempts").is_dir() else []
        attempts = [a for a in attempts if (a / "config.json").is_file()]
        return attempts[-1] if attempts else trial

    def attempt_path(self, trial: Path, attempt: int | None = None) -> Path:
        if attempt is None:
            return self.latest_attempt(trial)
        if attempt == 1:
            if (trial / "config.json").is_file() or (trial / "result.json").is_file():
                return trial
            raise HTTPException(404, "运行轮次不存在")
        if attempt < 1:
            raise HTTPException(404, "运行轮次不存在")
        attempts_root = trial / "attempts"
        direct = attempts_root / f"attempt-{attempt:03d}"
        if direct.is_dir() and ((direct / "config.json").is_file() or (direct / "result.json").is_file()):
            return direct
        if attempts_root.is_dir():
            for child in sorted(attempts_root.glob("attempt-*")):
                suffix = child.name.removeprefix("attempt-")
                if suffix.isdigit() and int(suffix) == attempt and ((child / "config.json").is_file() or (child / "result.json").is_file()):
                    return child
        raise HTTPException(404, "运行轮次不存在")

    def _root_path(self, identifier: str) -> Path:
        with self._lock:
            path = self._paths.get(identifier)
        if path is None:
            path = self.scan().get(identifier)
        if path is None or not path.is_dir():
            raise HTTPException(404, "运行记录不存在")
        return path

    def resolve(self, identifier: str, attempt: int | None = None) -> Path:
        return self.attempt_path(self._root_path(identifier), attempt)

    def summary(self, path: Path) -> dict[str, Any]:
        latest = self.latest_attempt(path)
        config = _read(latest / "config.json")
        result = _read(latest / "result.json")
        lifecycle = _read(latest / "lifecycle.json")
        score = _read(latest / "score-breakdown.json")
        agent = config.get("agent") or {}
        task_path = (config.get("task") or {}).get("path") or ""
        rewards = (result.get("verifier_result") or {}).get("rewards") or {}
        reward = rewards.get("reward")
        if reward is None and isinstance(score.get("normalized_score"), (int, float)):
            reward = score["normalized_score"]
        status = result.get("status") or result.get("trial_status")
        if not status:
            # No result yet: running while Harbor keeps renewing its heartbeat,
            # otherwise the run was interrupted before writing one.
            expires = lifecycle.get("heartbeat_expires_at")
            alive = False
            if expires:
                try:
                    alive = datetime.fromisoformat(expires.replace("Z", "+00:00")) > datetime.now(timezone.utc)
                except ValueError:
                    alive = False
            status = "running" if alive or not lifecycle else "interrupted"
        relative = path.relative_to(self.root)
        harness = str(agent.get("import_path") or agent.get("name") or "").rsplit(":", 1)[-1]
        identity = lifecycle.get("identity") or {}
        failures = result.get("failures") or []
        failure_codes = [
            str(item.get("code") or "").strip()
            for item in failures
            if isinstance(item, dict)
        ]
        timeout_only = (
            status == "AGENT_FAILED"
            and reward is not None
            and bool(failure_codes)
            and all(code in {"agent_timeout", "world_deadline"} for code in failure_codes)
        )
        if timeout_only:
            status = "SCORED"
            error = None
            timeout_reason = "world_deadline" if "world_deadline" in failure_codes else "agent_timeout"
        else:
            error = _result_error(result)
            timeout_reason = None
        return {
            "id": self.identifier(path),
            "name": str(relative),
            "experiment": relative.parts[0] if len(relative.parts) > 1 else "",
            "task_id": _task_id(task_path, result or identity) or relative.parts[-2 if len(relative.parts) > 1 else -1],
            "harness": _HARNESS_LABELS.get(harness, harness or "?"),
            "model": agent.get("model_name") or "?",
            "status": status,
            "reward": reward,
            "error": error,
            "timeout_reason": timeout_reason,
            "attempts": len(list((path / "attempts").glob("attempt-*"))) if (path / "attempts").is_dir() else 0,
            "started_at": result.get("started_at") or lifecycle.get("started_at"),
            "finished_at": result.get("finished_at"),
        }

    def summaries(self) -> list[dict[str, Any]]:
        rows = []
        for path in self.scan().values():
            try:
                rows.append(self.summary(path))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        rows.sort(key=lambda row: str(row.get("started_at") or ""), reverse=True)
        return rows

    def detail_html(self, identifier: str, raw_url: str, *, attempt: int | None = None) -> str:
        path = self.resolve(identifier, attempt=attempt)
        trial = self.renderer.parse_trial(path, include_details=True)
        trial["viewer_id"] = identifier
        trial["path"] = str(path)
        config = {
            "watch": False,
            "standalone_api": False,
            "platform_theme": True,
            "platform_api": None,
            "live_media": False,
            "root": "local-trials",
            "raw_url": raw_url,
        }
        return self.renderer.generate_detail(trial, config)

    def _asset_in_dir(self, path: Path, name: str) -> Response | None:
        trial = self.renderer.parse_trial(path, include_details=True)
        for episode in trial.get("episodes", []):
            for image in episode.get("images", []):
                if self.renderer._asset_name(image) != name:
                    continue
                if image.get("inline_data"):
                    return Response(base64.b64decode(image["inline_data"], validate=True), media_type=image["media_type"])
                source = Path(image["source_path"]).resolve()
                if source.is_relative_to(path / "agent") and source.is_file():
                    return FileResponse(source, media_type=image["media_type"])
        recording = trial.get("recording") or {}
        for key, name_key, media_type in (("source_video", "video_name", "video/mp4"), ("source_poster", "poster_name", "image/png")):
            if recording.get(name_key) == name and recording.get(key):
                source = Path(recording[key]).resolve()
                if source.is_relative_to(path / "media/desktop") and source.is_file():
                    return FileResponse(source, media_type=media_type)
        return None

    def asset(self, identifier: str, name: str, *, attempt: int | None = None) -> Response:
        if attempt is not None:
            found = self._asset_in_dir(self.resolve(identifier, attempt=attempt), name)
            if found is not None:
                return found
            raise HTTPException(404, "资源不存在")
        root = self._root_path(identifier)
        candidates = [self.latest_attempt(root)]
        if (root / "attempts").is_dir():
            for child in reversed(sorted((root / "attempts").glob("attempt-*"))):
                if child not in candidates and (child / "config.json").is_file():
                    candidates.append(child)
        if root not in candidates and (root / "config.json").is_file():
            candidates.append(root)
        for path in candidates:
            found = self._asset_in_dir(path, name)
            if found is not None:
                return found
        raise HTTPException(404, "资源不存在")


_HARNESS_LABELS = {
    "LifeWorldClaude": "claude-code",
    "LifeWorldCodex": "codex",
    "LifeWorldOpenCode": "opencode",
    "LifeWorldOpenHands": "openhands-sdk",
    "LifeWorldOpenClaw": "openclaw",
    "LifeWorldDSH": "dsh",
}


def _result_error(result: dict) -> str | None:
    failures = result.get("failures")
    if isinstance(failures, list) and failures:
        parts = []
        for item in failures:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            msg = str(item.get("message") or item.get("detail") or item.get("reason") or "").strip()
            text = f"{code}: {msg}" if (code and msg) else (msg or code)
            if text and text not in parts:
                parts.append(text)
        if parts:
            return " | ".join(parts)[:320]
    exc = result.get("exception_info")
    if isinstance(exc, dict):
        et = str(exc.get("exception_type") or "").strip()
        em = str(exc.get("exception_message") or "").strip()
        if et or em:
            return (f"{et}: {em}" if (et and em) else (em or et))[:320]
    return None


def _task_id(task_path: str, result: dict) -> str:
    """The authored task id: from the result, the compiled task, or its path."""
    # Harbor records "lifeworld/<task-id>-release-<registry>-<n>[-...]".
    name = str(result.get("task_name") or "")
    if name:
        return name.split("/", 1)[-1].split("-release-", 1)[0]
    if not task_path:
        return ""
    path = Path(task_path)
    return path.parent.name if path.name == "task" else path.name
