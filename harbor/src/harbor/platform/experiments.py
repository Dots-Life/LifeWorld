"""Local experiment groups: tasks x harnesses x models, run on this machine.

A group is persisted under ``<state>/experiments/<name>/``: ``config.json``
(the submitted form), ``cells.json`` (one row per task x harness x model with
its state), and one trial config plus log per cell. The runner compiles each
task once per Engine image (``<state>/compiled/<image-tag>/<task>``), then runs
up to ``concurrency`` cells at a time with ``scripts/run_local_trial.sh``,
which owns the controller container, the model gateway and retries.
Submitting the same name again resumes its unfinished cells.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .i18n import t
from .rejudge import can_rejudge_attempt

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
TERMINAL = {"done", "failed", "cancelled"}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_EXC_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Fault))\s*:\s*(.+?)\s*$"
)
_GENERIC_NO_RESULT_PREFIX = "run_local_trial 退出码"

# Agent harnesses available in this repository (harbor/agents/lifeworld).
HARNESSES = {
    "claude-code": {
        "label": "Claude Code", "protocol": "anthropic",
        "import_path": "harbor.agents.lifeworld.claude:LifeWorldClaude",
        "kwargs": {"version": "2.1.170", "config_directory": "/home/user/.config/Claude", "sandbox_marker": False},
        "model_env": [
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_FABLE_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL",
        ],
        "env": {"DESKTOP_SCREENSHOT_DELAY_MS": "6000", "NO_PROXY": "*", "no_proxy": "*"},
        "anthropic_env": True,
    },
    "codex": {
        "label": "Codex", "protocol": "responses",
        "import_path": "harbor.agents.lifeworld.adapters:LifeWorldCodex",
        "kwargs": {"version": "0.153.4", "config_directory": "/home/user/.config/Codex"},
    },
    "opencode": {
        "label": "OpenCode", "protocol": "anthropic",
        "import_path": "harbor.agents.lifeworld.adapters:LifeWorldOpenCode",
        "kwargs": {"version": "1.18.31", "config_directory": "/home/user/.config/opencode"},
    },
    "openhands-sdk": {
        "label": "OpenHands SDK", "protocol": "openai",
        "import_path": "harbor.agents.lifeworld.adapters:LifeWorldOpenHands",
        "kwargs": {"version": "1.49.2", "config_directory": "/home/user/.config/OpenHands", "max_iterations": 2000},
    },
    "openclaw": {
        "label": "OpenClaw", "protocol": "anthropic",
        "import_path": "harbor.agents.lifeworld.extended:LifeWorldOpenClaw",
        "kwargs": {"version": "2026.4.15", "config_directory": "/home/user/.config/OpenClaw"},
    },
    "dsh": {
        "label": "DeepSeek Harness", "protocol": "anthropic",
        "import_path": "harbor.agents.lifeworld.extended:LifeWorldDSH",
        "kwargs": {"version": "0.1.0-rc.7", "config_directory": "/home/user/.config/DSH"},
    },
}


def free_port() -> int:
    """A free TCP port for one trial's model gateway (host network)."""
    import socket

    with socket.socket() as probe:
        probe.bind(("0.0.0.0", 0))
        return probe.getsockname()[1]


def _controller_name(name: str, index: int) -> str:
    return f"lifeworld-trial-{name}-{index:04d}"[:120]


_DNS_LABEL_RE = re.compile(r"[^a-z0-9-]+")


def _engine_resource_name(session_id: str) -> str:
    """Match harbor.environments.lifeworld.engine_runtime._resource_name exactly."""
    stem = _DNS_LABEL_RE.sub("-", session_id.lower()).strip("-") or "trial"
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:10]
    return f"lw-{stem[:43].rstrip('-')}-{digest}"


def _cell_container_names(name: str, index: int, max_attempts: int = 20) -> list[str]:
    """Deterministic controller + World Engine + Engine-gateway container names for one cell."""
    names = [_controller_name(name, index)]
    base_trial = f"{name}-{index:04d}"
    session_ids = [base_trial, *(f"{base_trial}-attempt{k}" for k in range(2, max_attempts + 1))]
    for sid in session_ids:
        res = _engine_resource_name(sid)
        names.append(res)
        names.append(f"{res}-gw")
    return names


def _remove_cell_containers(name: str, index: int) -> None:
    """Best-effort remove the controller and any sibling World Engine containers for a cell."""
    candidates = set(_cell_container_names(name, index))
    try:
        listed = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if listed.returncode != 0:
            return
        present = [c for c in listed.stdout.splitlines() if c in candidates]
        if present:
            subprocess.run(["docker", "rm", "-f", *present], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _terminate_process(process: subprocess.Popen | None, *, grace_sec: float = 5.0) -> None:
    """Terminate a child process cleanly, falling back to SIGKILL after ``grace_sec``."""
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=grace_sec)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=5.0)
        except (OSError, subprocess.SubprocessError):
            pass


_ATTEMPT_DIR_RE = re.compile(r"^attempt-(\d+)$")
_TIMEOUT_COMPLETION_CODES = frozenset({"agent_timeout", "world_deadline"})


def _scored_timeout_reason(result: dict | None, reward: float | None) -> str | None:
    """Return the timeout code when a trial ended only due to agent/world timeout and still scored."""
    if not isinstance(result, dict) or reward is None:
        return None
    if str(result.get("status") or "") != "AGENT_FAILED":
        return None
    failures = result.get("failures")
    if not isinstance(failures, list) or not failures:
        return None
    codes = [str(item.get("code") or "").strip() for item in failures if isinstance(item, dict)]
    if not codes or any(code not in _TIMEOUT_COMPLETION_CODES for code in codes):
        return None
    return "world_deadline" if "world_deadline" in codes else "agent_timeout"


def _parse_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _attempt_dirs(trial_dir: Path | None) -> list[tuple[int, Path]]:
    """Return sorted ``(attempt_number, directory)`` pairs present on disk."""
    if trial_dir is None or not trial_dir.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    if (trial_dir / "config.json").is_file() or (trial_dir / "result.json").is_file():
        found.append((1, trial_dir))
    attempts_root = trial_dir / "attempts"
    if attempts_root.is_dir():
        extra: list[tuple[int, Path]] = []
        for child in attempts_root.iterdir():
            if not child.is_dir():
                continue
            match = _ATTEMPT_DIR_RE.fullmatch(child.name)
            if not match:
                continue
            num = int(match.group(1))
            if num < 2:
                continue
            if (child / "config.json").is_file() or (child / "result.json").is_file():
                extra.append((num, child))
        extra.sort(key=lambda pair: pair[0])
        found.extend(extra)
    return found


def _is_retryable_fault(result: dict | None) -> bool:
    if not isinstance(result, dict):
        return False
    status = str(result.get("status") or "")
    if not status.endswith("_FAULTED"):
        return False
    failures = result.get("failures")
    if not isinstance(failures, list) or not failures:
        return False
    return all(isinstance(item, dict) and item.get("retryable") is True for item in failures)


def _attempt_entry(attempt_num: int, attempt_dir: Path, *, is_latest: bool, cell_state: str, cell_started_at: Any) -> dict[str, Any]:
    """Summarize one attempt strictly from its own directory (never falls back to prior attempts)."""
    result = _read(attempt_dir / "result.json")
    result_dict = result if isinstance(result, dict) else None
    lifecycle = _read(attempt_dir / "lifecycle.json")
    lifecycle_dict = lifecycle if isinstance(lifecycle, dict) else {}
    viewable = (attempt_dir / "config.json").is_file() and (
        (attempt_dir / "agent").is_dir() or result_dict is not None
    )
    started_at = (
        _parse_ts((result_dict or {}).get("started_at"))
        or _parse_ts(lifecycle_dict.get("started_at"))
        or (_parse_ts(cell_started_at) if is_latest else None)
    )
    if started_at is None:
        cfg_file = attempt_dir / "config.json"
        if cfg_file.is_file():
            try:
                started_at = cfg_file.stat().st_mtime
            except OSError:
                started_at = None
    if result_dict is not None:
        status = result_dict.get("status")
        reward: float | None = None
        rewards = (result_dict.get("verifier_result") or {}).get("rewards") or {}
        val = rewards.get("reward")
        if isinstance(val, (int, float)):
            reward = float(val)
        else:
            score = _read(attempt_dir / "score-breakdown.json")
            if isinstance(score, dict) and isinstance(score.get("normalized_score"), (int, float)):
                reward = float(score["normalized_score"])
        timeout_reason = _scored_timeout_reason(result_dict, reward)
        if timeout_reason is not None:
            status = "SCORED"
            err = None
        else:
            status_str = str(status or "")
            err = _extract_result_error(result_dict) if (status_str.endswith("_FAULTED") or status_str == "AGENT_FAILED") else None
        return {
            "attempt": attempt_num,
            "state": "done",
            "status": status,
            "reward": reward,
            "error": err,
            "timeout_reason": timeout_reason,
            "started_at": started_at,
            "finished_at": _parse_ts(result_dict.get("finished_at")),
            "viewable": viewable,
            "can_rejudge": can_rejudge_attempt(attempt_dir),
            "_retryable_fault": _is_retryable_fault(result_dict),
        }
    state = cell_state if (is_latest and cell_state in {"running", "compiling", "cancelled"}) else "failed"
    return {
        "attempt": attempt_num,
        "state": state,
        "status": None,
        "reward": None,
        "error": None,
        "timeout_reason": None,
        "started_at": started_at,
        "finished_at": None,
        "viewable": viewable,
        "can_rejudge": False,
        "_retryable_fault": False,
    }


def _latest_result(trial_dir: Path) -> dict | None:
    """The result of the last attempt (retries live in attempts/attempt-NNN)."""
    attempts = sorted((trial_dir / "attempts").glob("attempt-*/result.json"))
    for path in [*reversed(attempts), trial_dir / "result.json"]:
        value = _read(path)
        if isinstance(value, dict):
            return value
    return None


def _latest_attempt_dir(trial_dir: Path) -> Path:
    attempts = sorted((trial_dir / "attempts").glob("attempt-*")) if (trial_dir / "attempts").is_dir() else []
    attempts = [a for a in attempts if (a / "config.json").is_file()]
    return attempts[-1] if attempts else trial_dir


def _trial_id_if_viewable(trial_dir: Path | None) -> str | None:
    if trial_dir is None or not trial_dir.is_dir():
        return None
    if not (trial_dir / "config.json").is_file():
        return None
    if not (trial_dir / "agent").is_dir() and not (trial_dir / "result.json").is_file():
        return None
    return hashlib.sha256(str(trial_dir.resolve()).encode()).hexdigest()[:24]


def _extract_reward(trial_dir: Path | None, result: dict | None = None) -> float | None:
    if result is None and trial_dir is not None:
        result = _latest_result(trial_dir)
    if isinstance(result, dict):
        rewards = (result.get("verifier_result") or {}).get("rewards") or {}
        val = rewards.get("reward")
        if isinstance(val, (int, float)):
            return float(val)
    if trial_dir is not None and trial_dir.is_dir():
        latest = _latest_attempt_dir(trial_dir)
        score = _read(latest / "score-breakdown.json")
        if isinstance(score, dict) and isinstance(score.get("normalized_score"), (int, float)):
            return float(score["normalized_score"])
    return None


def _extract_result_error(result: dict | None) -> str | None:
    if not isinstance(result, dict):
        return None
    failures = result.get("failures")
    if isinstance(failures, list) and failures:
        parts: list[str] = []
        for item in failures:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            msg = str(item.get("message") or item.get("detail") or item.get("reason") or "").strip()
            text = f"{code}: {msg}" if (code and msg) else (msg or code)
            if text and text not in parts:
                parts.append(text)
        if parts:
            return " | ".join(parts)[:360]
    exc = result.get("exception_info")
    if isinstance(exc, dict):
        et = str(exc.get("exception_type") or "").strip()
        em = str(exc.get("exception_message") or "").strip()
        if et or em:
            return (f"{et}: {em}" if (et and em) else (em or et))[:360]
    return None


def _extract_gateway_hint(gateway_dir: Path | None, target_models: list[str] | None = None) -> str | None:
    if gateway_dir is None or not gateway_dir.is_dir():
        return None
    avail = _read(gateway_dir / "availability.json")
    failed_models: list[str] = []
    if isinstance(avail, dict):
        focus = set(target_models or [])
        for name, row in avail.items():
            if not isinstance(row, dict):
                continue
            if not row.get("protocols") and (not focus or name in focus):
                failed_models.append(name)
        if not failed_models:
            failed_models = [n for n, row in avail.items() if isinstance(row, dict) and not row.get("protocols")]
    reason_detail = ""
    gw_log = gateway_dir / "gateway.log"
    if gw_log.is_file():
        try:
            text = gw_log.read_text(encoding="utf-8", errors="replace")[-120_000:]
        except OSError:
            text = ""
        for raw_line in text.splitlines():
            line = _ANSI_RE.sub("", raw_line).strip()
            if "Exception occured -" in line:
                snippet = line.split("Exception occured -", 1)[1].strip()
                if target_models and any(m in snippet for m in target_models):
                    reason_detail = snippet
                    break
                if not reason_detail:
                    reason_detail = snippet
            elif not reason_detail and any(
                tok in line
                for tok in ("Missing credentials", "AuthenticationError", "NotFoundError", "APIConnectionError")
            ):
                reason_detail = line
    parts: list[str] = []
    if failed_models:
        parts.append("preflight failed for " + ", ".join(failed_models[:3]))
    if reason_detail:
        parts.append(reason_detail[:220])
    return "; ".join(parts) if parts else None


def _extract_log_error(
    log_path: Path | None,
    gateway_dir: Path | None = None,
    target_models: list[str] | None = None,
) -> str | None:
    if log_path is None or not log_path.is_file():
        return None
    try:
        raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]
    except OSError:
        return None
    cleaned: list[str] = []
    for raw in raw_lines:
        line = _ANSI_RE.sub("", raw).strip()
        if not line:
            continue
        if set(line) <= set("╭╰╮╯─━═│ "):
            continue
        cleaned.append(line)

    found: str | None = None
    for idx in range(len(cleaned) - 1, -1, -1):
        line = cleaned[idx]
        if line.startswith("!! "):
            found = line[3:].strip()
            break
        if _EXC_LINE_RE.match(line):
            # Join short wrapped continuation line(s) from Rich tracebacks.
            joined = line
            nxt = idx + 1
            while nxt < len(cleaned):
                cont = cleaned[nxt]
                if (
                    cont.startswith("===")
                    or cont.startswith("│")
                    or cont.startswith("!!")
                    or _EXC_LINE_RE.match(cont)
                    or len(joined) > 220
                ):
                    break
                joined = f"{joined} {cont}"
                nxt += 1
            found = joined
            break
    if not found:
        for line in reversed(cleaned):
            if line.startswith("ERROR:") or line.startswith("fatal:") or "Exception:" in line:
                found = line
                break
    if not found:
        return None
    if "preflight" in found.lower() or "model_protocol_unavailable" in found.lower():
        gw_hint = _extract_gateway_hint(gateway_dir, target_models)
        if gw_hint:
            return f"{found} ({gw_hint})"[:420]
    return found[:360]


class PlatformError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class Settings:
    """Machine-level settings shared by the runner, the models page and the CLI."""

    def __init__(self, *, repo: Path, state: Path, models: Path, credentials: Path,
                 bundle: Path | None, engine_image: str | None,
                 max_concurrent_trials: int | None = None,
                 backend_plugin: str | None = None):
        self.repo = repo.resolve()
        self.state = state.resolve()
        self.models = models.resolve()
        self.credentials = credentials.resolve()
        self.bundle = bundle.resolve() if bundle else None
        self.engine_image = engine_image
        self.backend_plugin = (
            backend_plugin.strip()
            if isinstance(backend_plugin, str) and backend_plugin.strip()
            else None
        )
        self.max_concurrent_trials = (
            max(1, int(max_concurrent_trials))
            if max_concurrent_trials is not None
            else None
        )
        self.trials_dir = self.state / "trials"
        self.experiments_dir = self.state / "platform" / "experiments"
        self.compiled_dir = self.state / "platform" / "compiled"


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class ContentRoots:
    """Task registries: any directory with task/ and (catalog.json or collections/) under the given roots."""

    def __init__(self, roots: list[Path]):
        self.roots = [root.resolve() for root in roots]

    def list(self) -> list[dict]:
        found = []
        for base in self.roots:
            if not base.is_dir():
                continue
            candidates = [base] + sorted(base.glob("*")) + sorted(base.glob("*/*"))
            for root in candidates:
                if root.is_symlink() or not (root / "task").is_dir():
                    continue
                has_catalog = (root / "catalog.json").is_file()
                has_collections = (root / "collections").is_dir()
                if has_catalog or has_collections:
                    collections = (
                        sorted(p.stem for p in (root / "collections").glob("*.json"))
                        if has_collections
                        else []
                    )
                    label = str(root.relative_to(base.parent)) if root != base.parent else root.name
                    found.append({
                        "path": str(root),
                        "label": label,
                        "collections": collections,
                    })
        unique = {row["path"]: row for row in found}
        return list(unique.values())

    def get(self, path: str, *, lang: str = "en") -> Path:
        if path not in {row["path"] for row in self.list()}:
            raise PlatformError(t(lang, "err_invalid_registry"))
        return Path(path)

    def tasks(self, path: str, collection: str | None, *, lang: str = "en") -> list[str]:
        root = self.get(path, lang=lang)
        if collection:
            value = _read(root / "collections" / f"{collection}.json")
            if value is None:
                raise PlatformError(t(lang, "err_collection_missing"), 404)
            return sorted(Path(p).name for p in value.get("package_roots", []) if Path(p).parts[:1] == ("task",))
        return sorted(p.name for p in (root / "task").iterdir() if (p / "task.json").is_file())


class Runner:
    def __init__(
        self,
        settings: Settings,
        content: ContentRoots,
        models,
        on_publish_board=None,
        on_delete_board=None,
        index=None,
        on_state_change=None,
    ):
        self.settings = settings
        self.content = content
        self.models = models
        self.on_publish_board = on_publish_board
        self.on_delete_board = on_delete_board
        self.index = index
        self.on_state_change = on_state_change
        self._launcher = None
        if settings.backend_plugin:
            from harbor.environments.lifeworld.backends import resolve_backend

            launcher_cls = resolve_backend("trial_launcher", settings.backend_plugin)
            self._launcher = launcher_cls(settings)
        self._lock = threading.RLock()
        self._processes: dict[tuple[str, int], subprocess.Popen] = {}
        self._compiles: dict[str, threading.Lock] = {}
        self._reserved_ports: set[int] = set()
        self._per_model_concurrency: dict[str, int] = {}
        self._load_concurrency()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="experiment-runner", daemon=True)

    @property
    def _concurrency_path(self) -> Path:
        return self.settings.state / "platform" / "concurrency.json"

    def _load_concurrency(self) -> None:
        raw = _read(self._concurrency_path)
        if not isinstance(raw, dict):
            return
        if "max_concurrent_trials" in raw:
            val = raw["max_concurrent_trials"]
            if val is None or (type(val) is int and 1 <= val <= 512):
                self.settings.max_concurrent_trials = val
        per_model = raw.get("per_model")
        if isinstance(per_model, dict):
            self._per_model_concurrency = {
                str(k): int(v)
                for k, v in per_model.items()
                if isinstance(k, str) and k.strip() and type(v) is int and 1 <= v <= 512
            }

    def concurrency_state(self) -> dict:
        with self._lock:
            active_total = 0
            queued_total = 0
            active_by_model: dict[str, int] = {}
            for name in self._groups():
                for cell in self._cells(name):
                    st = cell.get("state")
                    if st in {"running", "compiling"}:
                        active_total += 1
                        model = str(cell.get("model") or "")
                        if model:
                            active_by_model[model] = active_by_model.get(model, 0) + 1
                    elif st == "queued":
                        queued_total += 1
            return {
                "max_concurrent_trials": self.settings.max_concurrent_trials,
                "per_model": dict(sorted(self._per_model_concurrency.items())),
                "active_total": active_total,
                "queued_total": queued_total,
                "active_by_model": dict(sorted(active_by_model.items())),
            }

    def set_concurrency(self, payload: dict, *, lang: str = "en") -> dict:
        if not isinstance(payload, dict):
            raise PlatformError(t(lang, "err_invalid_config"), 400)
        with self._lock:
            new_global = self.settings.max_concurrent_trials
            if "max_concurrent_trials" in payload:
                raw_g = payload["max_concurrent_trials"]
                if raw_g in (None, "", 0):
                    new_global = None
                else:
                    try:
                        parsed = int(raw_g)
                    except (TypeError, ValueError) as exc:
                        raise PlatformError("max_concurrent_trials" + t(lang, "err_must_be_number"), 400) from exc
                    if isinstance(raw_g, bool) or not 1 <= parsed <= 512:
                        raise PlatformError(f"max_concurrent_trials{t(lang, 'err_range')}1–512", 400)
                    new_global = parsed
            new_per_model = dict(self._per_model_concurrency)
            if "per_model" in payload:
                raw_pm = payload["per_model"]
                if not isinstance(raw_pm, dict):
                    raise PlatformError(t(lang, "err_invalid_config"), 400)
                updated: dict[str, int] = {}
                for k, v in raw_pm.items():
                    key = str(k).strip()
                    if not key or v in (None, "", 0):
                        continue
                    try:
                        parsed = int(v)
                    except (TypeError, ValueError) as exc:
                        raise PlatformError(f"{key}{t(lang, 'err_must_be_number')}", 400) from exc
                    if isinstance(v, bool) or not 1 <= parsed <= 512:
                        raise PlatformError(f"{key}{t(lang, 'err_range')}1–512", 400)
                    updated[key] = parsed
                new_per_model = updated
            self.settings.max_concurrent_trials = new_global
            self._per_model_concurrency = new_per_model
            _write(
                self._concurrency_path,
                {
                    "max_concurrent_trials": new_global,
                    "per_model": new_per_model,
                },
            )
            self._notify_state_change()
        self._wake.set()
        return self.concurrency_state()

    def set_experiment_concurrency(self, name: str, concurrency: int, *, lang: str = "en") -> dict:
        if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 64:
            raise PlatformError(f"concurrency{t(lang, 'err_range')}1–64", 400)
        with self._lock:
            folder = self.settings.experiments_dir / name
            config_path = folder / "config.json"
            config = _read(config_path)
            if not isinstance(config, dict):
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            config["concurrency"] = concurrency
            _write(config_path, config)
            self._notify_state_change()
        self._wake.set()
        return self.group(name, lang=lang)

    def start(self) -> None:
        # Cells left "running" by a previous platform process lost their
        # process; clean up any stale controller/World Engine containers so the
        # re-queued run does not collide on container names.
        for group in self._groups():
            cells = self._cells(group)
            changed = False
            for cell in cells:
                if cell["state"] in {"running", "compiling"}:
                    _remove_cell_containers(group, int(cell["index"]))
                    cell["state"], changed = "queued", True
            if changed:
                self._save_cells(group, cells)
        self._thread.start()

    # -- groups ---------------------------------------------------------

    def _groups(self) -> list[str]:
        root = self.settings.experiments_dir
        return sorted(p.name for p in root.iterdir() if (p / "config.json").is_file()) if root.is_dir() else []

    def _cells(self, group: str) -> list[dict]:
        return _read(self.settings.experiments_dir / group / "cells.json", [])

    def _exp_mtime_sig(self, group: str) -> str:
        folder = self.settings.experiments_dir / group
        parts: list[str] = []
        for fn in ("config.json", "cells.json"):
            try:
                st = (folder / fn).stat()
                parts.append(f"{fn}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append(f"{fn}:0:0")
        return "|".join(parts)

    def _notify_state_change(self) -> None:
        if self.index is not None:
            self.index.bump_revision()
        if callable(self.on_state_change):
            try:
                self.on_state_change()
            except Exception:
                pass

    def _save_cells(self, group: str, cells: list[dict]) -> None:
        _write(self.settings.experiments_dir / group / "cells.json", cells)
        self._notify_state_change()

    def build(self, form: dict, *, lang: str = "en") -> dict:
        if not isinstance(form, dict):
            raise PlatformError(t(lang, "err_invalid_config"))
        name = str(form.get("name") or "").strip()
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_invalid_exp_name"))
        models = [str(m) for m in form.get("models") or []]
        harnesses = [str(h) for h in form.get("harnesses") or []]
        if not models or not harnesses:
            raise PlatformError(t(lang, "err_pick_model_harness"))
        unknown = sorted(set(harnesses) - set(HARNESSES))
        if unknown:
            raise PlatformError(t(lang, "err_unknown_harness") + ", ".join(unknown))
        known = {m["model_name"] for m in self.models.list()}
        for key in ("actor_model", "judge_model"):
            if form.get(key):
                models_needed = [form[key]]
            else:
                raise PlatformError(t(lang, "err_pick_actor" if key == "actor_model" else "err_pick_judge"))
            missing = [m for m in models_needed if m not in known]
            if missing:
                raise PlatformError(t(lang, "err_model_unregistered") + missing[0])
        missing = sorted(set(models) - known)
        if missing:
            raise PlatformError(t(lang, "err_model_unregistered") + ", ".join(missing))
        root = str(self.content.get(str(form.get("package_root") or ""), lang=lang))
        collection = str(form.get("collection") or "").strip()
        task_ids = [str(t_id) for t_id in form.get("task_ids") or []]
        if bool(collection) == bool(task_ids):
            raise PlatformError(t(lang, "err_scope_xor"))
        tasks = self.content.tasks(root, collection or None, lang=lang) if collection else task_ids
        available = set(self.content.tasks(root, None, lang=lang))
        bad = sorted(set(tasks) - available)
        if bad:
            raise PlatformError(t(lang, "err_task_missing") + ", ".join(bad[:5]))
        def number(key, low, high, default):
            value = form.get(key)
            if value in (None, ""):
                return default
            try:
                value = int(float(value))
            except (TypeError, ValueError) as error:
                raise PlatformError(f"{key}{t(lang, 'err_must_be_number')}") from error
            if not low <= value <= high:
                raise PlatformError(f"{key}{t(lang, 'err_range')}{low}–{high}")
            return value
        return {
            "name": name,
            "comment": str(form.get("comment") or "").strip(),
            "package_root": root,
            "collection": collection,
            "tasks": tasks,
            "models": models,
            "harnesses": harnesses,
            "actor_model": str(form["actor_model"]),
            "judge_model": str(form["judge_model"]),
            "concurrency": number("concurrency", 1, 64, 1),
            "agent_timeout_sec": number("agent_timeout_sec", 600, 7 * 24 * 3600, 43200),
            "record_video": bool(form.get("record_video")),
            "publish_board": bool(form.get("publish_board", True)),
        }

    def submit(self, form: dict, *, lang: str = "en") -> dict:
        config = self.build(form, lang=lang)
        folder = self.settings.experiments_dir / config["name"]
        with self._lock:
            previous = _read(folder / "config.json")
            if previous is not None:
                same = {k: v for k, v in previous.items() if k not in {"submitted_at", "comment", "concurrency", "publish_board"}}
                new = {k: v for k, v in config.items() if k not in {"comment", "concurrency", "publish_board"}}
                if same != new:
                    raise PlatformError(t(lang, "err_exp_conflict"), 409)
                cells = self._cells(config["name"])
                for cell in cells:
                    if cell["state"] in {"failed", "cancelled"}:
                        cell.update(state="queued", error=None)
                previous["concurrency"] = config["concurrency"]
                previous["publish_board"] = config["publish_board"]
                _write(folder / "config.json", previous)
            else:
                config["submitted_at"] = time.time()
                _write(folder / "config.json", config)
                cells = [
                    {"index": i, "task": t_id, "harness": h, "model": m, "state": "queued", "error": None,
                     "trial_dir": None, "started_at": None, "finished_at": None}
                    for i, (m, t_id, h) in enumerate((m, t_id, h) for m in config["models"] for t_id in config["tasks"] for h in config["harnesses"])
                ]
            self._save_cells(config["name"], cells)
        if config.get("publish_board") and callable(self.on_publish_board):
            self.on_publish_board(config["name"])
        self._wake.set()
        return self.group(config["name"], lang=lang)

    def cancel(self, name: str, *, indices: list[int] | None = None, lang: str = "en") -> dict:
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        to_cleanup: list[tuple[int, subprocess.Popen | None]] = []
        with self._lock:
            cells = self._cells(name)
            if not cells:
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            target_set = set(indices) if indices is not None else None
            now = time.time()
            for cell in cells:
                idx = int(cell["index"])
                if target_set is not None and idx not in target_set:
                    continue
                if cell["state"] == "queued":
                    cell["state"] = "cancelled"
                    cell["finished_at"] = now
                    cell.pop("rejudging_attempt", None)
                    continue
                process = self._processes.pop((name, idx), None)
                if process is not None and process.poll() is None:
                    to_cleanup.append((idx, process))
                    cell["state"] = "cancelled"
                    cell["finished_at"] = now
                    cell.pop("rejudging_attempt", None)
                elif cell["state"] in {"running", "compiling"}:
                    to_cleanup.append((idx, None))
                    cell["state"] = "cancelled"
                    cell["finished_at"] = now
                    cell.pop("rejudging_attempt", None)
            self._save_cells(name, cells)
        # Perform container removal and process termination OUTSIDE self._lock so
        # slow Docker teardown never blocks scheduling or other API requests.
        for idx, process in to_cleanup:
            if self._launcher is not None:
                self._launcher.cleanup_cell(name, idx)
            else:
                _remove_cell_containers(name, idx)
            _terminate_process(process)
        return self.group(name, lang=lang)

    def _gateway_dir(self, name: str, index: int) -> Path:
        return self.settings.state / "platform" / "gateways" / f"{name}-{index:04d}"

    def _cell_log_path(self, name: str, index: int) -> Path:
        return self.settings.experiments_dir / name / "cells" / f"{index:04d}.log"

    def _enrich_cell(self, name: str, config: dict, cell: dict) -> dict:
        row = dict(cell)
        index = int(row.get("index", 0))
        log_path = self._cell_log_path(name, index)
        gw_dir = self._gateway_dir(name, index)
        row["log_exists"] = log_path.is_file()
        row["has_gateway_log"] = (gw_dir / "gateway.log").is_file()

        trial_dir_raw = row.get("trial_dir")
        trial_dir = Path(trial_dir_raw) if trial_dir_raw else None
        if trial_dir is None:
            models = config.get("models") or []
            subdir = (
                f"{name}/{row['task']}/{row['harness']}"
                + ("" if len(models) == 1 else f"/{row['model']}")
            )
            candidate = self.settings.trials_dir / subdir
            if candidate.is_dir():
                trial_dir = candidate
        row["trial_id"] = _trial_id_if_viewable(trial_dir)

        cell_state = str(row.get("state") or "")
        attempt_pairs = _attempt_dirs(trial_dir)
        attempts: list[dict[str, Any]] = []
        for idx_pos, (att_num, att_dir) in enumerate(attempt_pairs):
            is_last = idx_pos == len(attempt_pairs) - 1
            attempts.append(
                _attempt_entry(
                    att_num,
                    att_dir,
                    is_latest=is_last,
                    cell_state=cell_state,
                    cell_started_at=row.get("started_at"),
                )
            )

        rejudging_att = row.get("rejudging_attempt")
        if cell_state == "running" and isinstance(rejudging_att, int) and attempts:
            for item in attempts:
                if item["attempt"] == rejudging_att:
                    item["state"] = "running"
                    item["status"] = None
                    item["error"] = None
                    item["can_rejudge"] = False
                    break
        elif (
            cell_state in {"running", "compiling"}
            and attempts
            and attempts[-1]["state"] == "done"
        ):
            # Cell is actively running a new attempt (either automatic retry backoff
            # or a user-triggered retry) before the new attempt directory appears on disk.
            attempts.append(
                {
                    "attempt": attempts[-1]["attempt"] + 1,
                    "state": cell_state,
                    "status": None,
                    "reward": None,
                    "error": None,
                    "started_at": _parse_ts(row.get("started_at")) or attempts[-1].get("finished_at"),
                    "finished_at": None,
                    "viewable": False,
                    "can_rejudge": False,
                }
            )

        for item in attempts:
            item.pop("_retryable_fault", None)

        if cell_state in {"queued", "compiling"}:
            row["status"] = None
            row["reward"] = None
            row["error"] = None
            if cell_state == "compiling" and not attempts:
                attempts = [
                    {
                        "attempt": 1,
                        "state": "compiling",
                        "status": None,
                        "reward": None,
                        "error": None,
                        "started_at": _parse_ts(row.get("started_at")),
                        "finished_at": None,
                        "viewable": False,
                    }
                ]
        elif cell_state == "running":
            if attempts:
                latest = attempts[-1]
                row["status"] = latest["status"]
                row["reward"] = latest["reward"]
                row["error"] = latest["error"]
            else:
                row["status"] = None
                row["reward"] = None
                row["error"] = None
                attempts = [
                    {
                        "attempt": 1,
                        "state": "running",
                        "status": None,
                        "reward": None,
                        "error": None,
                        "started_at": _parse_ts(row.get("started_at")),
                        "finished_at": None,
                        "viewable": False,
                    }
                ]
        elif cell_state == "failed":
            err = row.get("error")
            if not err or str(err).startswith(_GENERIC_NO_RESULT_PREFIX):
                target_models = [
                    m for m in (row.get("model"), config.get("actor_model"), config.get("judge_model")) if m
                ]
                extracted = _extract_log_error(log_path, gw_dir, target_models)
                if extracted:
                    err = extracted
            row["status"] = None
            row["reward"] = None
            row["error"] = err
            if attempts and attempts[-1]["state"] != "done":
                attempts[-1]["state"] = "failed"
                attempts[-1]["error"] = err
                attempts[-1]["finished_at"] = attempts[-1].get("finished_at") or _parse_ts(row.get("finished_at"))
            else:
                next_num = (attempts[-1]["attempt"] + 1) if attempts else 1
                attempts.append(
                    {
                        "attempt": next_num,
                        "state": "failed",
                        "status": None,
                        "reward": None,
                        "error": err,
                        "started_at": _parse_ts(row.get("started_at")),
                        "finished_at": _parse_ts(row.get("finished_at")),
                        "viewable": False,
                    }
                )
        elif cell_state == "cancelled":
            if attempts and attempts[-1]["state"] != "done":
                attempts[-1]["state"] = "cancelled"
                attempts[-1]["finished_at"] = attempts[-1].get("finished_at") or _parse_ts(row.get("finished_at"))
            row["status"] = None
            row["reward"] = None
            row["error"] = row.get("error")
        else:
            # Terminal "done" (or legacy state): strictly reflect latest attempt.
            if attempts:
                latest = attempts[-1]
                if latest["status"] is not None:
                    row["status"] = latest["status"]
                if latest["reward"] is not None:
                    row["reward"] = latest["reward"]
                if latest.get("timeout_reason") is not None:
                    row["error"] = None
                    row["timeout_reason"] = latest["timeout_reason"]
                elif row.get("error") and str(row["error"]).startswith("rejudge:"):
                    latest["error"] = row["error"]
                elif not row.get("error") and latest["error"]:
                    row["error"] = latest["error"]
            else:
                result = _latest_result(trial_dir) if trial_dir is not None and trial_dir.is_dir() else None
                if row.get("reward") is None and trial_dir is not None and trial_dir.is_dir():
                    row["reward"] = _extract_reward(trial_dir, result)
                timeout_reason = _scored_timeout_reason(result, row.get("reward"))
                if timeout_reason is not None:
                    row["status"] = "SCORED"
                    row["error"] = None
                    row["timeout_reason"] = timeout_reason
                else:
                    if not row.get("status") and isinstance(result, dict) and result.get("status"):
                        row["status"] = result.get("status")
                    err = row.get("error")
                    status_str = str(row.get("status") or "")
                    if not err and (status_str.endswith("_FAULTED") or status_str == "AGENT_FAILED"):
                        err = _extract_result_error(result)
                    row["error"] = err

        row["attempts"] = attempts
        row["attempt_count"] = len(attempts)
        row["attempt_current"] = attempts[-1]["attempt"] if attempts else 0
        row["can_rejudge"] = bool(
            cell_state not in {"running", "compiling", "queued"}
            and attempts
            and attempts[-1].get("can_rejudge")
        )
        return row

    def rejudge(
        self,
        name: str,
        *,
        indices: list[int] | None = None,
        attempt: int | None = None,
        lang: str = "en",
    ) -> dict:
        """Re-score frozen evidence without re-running the Agent."""
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        jobs: list[tuple[int, Path, Path]] = []
        with self._lock:
            config = _read(self.settings.experiments_dir / name / "config.json")
            if config is None:
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            cells = self._cells(name)
            if not cells:
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            target_set = set(indices) if indices is not None else None
            include_complete = target_set is not None
            for cell in cells:
                idx = int(cell["index"])
                if target_set is not None and idx not in target_set:
                    continue
                if cell["state"] in {"running", "compiling", "queued"}:
                    continue
                trial_dir_raw = cell.get("trial_dir")
                if not trial_dir_raw:
                    models = config.get("models") or []
                    subdir = (
                        f"{name}/{cell['task']}/{cell['harness']}"
                        + ("" if len(models) == 1 else f"/{cell['model']}")
                    )
                    trial_dir = self.settings.trials_dir / subdir
                else:
                    trial_dir = Path(trial_dir_raw)
                att_pairs = _attempt_dirs(trial_dir)
                if not att_pairs:
                    continue
                if attempt is not None:
                    matched = [pair for pair in att_pairs if pair[0] == attempt]
                    if not matched:
                        continue
                    target_att, target_dir = matched[0]
                else:
                    target_att, target_dir = att_pairs[-1]
                latest_dir = att_pairs[-1][1]
                if not can_rejudge_attempt(target_dir, include_complete=include_complete):
                    continue
                cell.update(
                    state="running",
                    error=None,
                    status=None,
                    finished_at=None,
                    rejudging_attempt=target_att,
                )
                jobs.append((idx, target_dir, latest_dir))
            if not jobs:
                raise PlatformError(t(lang, "err_nothing_to_rejudge"), 400)
            self._save_cells(name, cells)
        for idx, target_dir, latest_dir in jobs:
            threading.Thread(
                target=self._rejudge_cell,
                args=(name, config, idx, target_dir, latest_dir),
                daemon=True,
            ).start()
        return self.group(name, lang=lang)

    def _rejudge_cell(
        self,
        name: str,
        config: dict,
        index: int,
        target_dir: Path,
        latest_dir: Path | None = None,
    ) -> None:
        folder = self.settings.experiments_dir / name / "cells"
        folder.mkdir(parents=True, exist_ok=True)
        port: int | None = None
        gw_dir = self.settings.state / "platform" / "gateways" / f"{name}-{index:04d}-rejudge"
        summary_dir = latest_dir or target_dir
        with (folder / f"{index:04d}.log").open("a", encoding="utf-8") as log:
            try:
                port = self._allocate_port()
                log.write(f"\n==> 基于冻结证据重评 {target_dir}\n")
                log.flush()
                cmd = (
                    self._launcher.rejudge_command(
                        target_dir, self.settings.models, self.settings.credentials
                    )
                    if self._launcher is not None
                    else [
                        "bash",
                        str(self.settings.repo / "scripts/rejudge_local_trial.sh"),
                        str(target_dir),
                        str(self.settings.models),
                        str(self.settings.credentials),
                    ]
                )
                process = subprocess.Popen(
                    cmd,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env={
                        **os.environ,
                        "LIFEWORLD_STATE": str(self.settings.state),
                        "LIFEWORLD_GATEWAY_PORT": str(port),
                        "LIFEWORLD_GATEWAY_DIR": str(gw_dir),
                        "LIFEWORLD_CONTROLLER_NAME": _controller_name(name, index),
                    },
                    start_new_session=True,
                )
                with self._lock:
                    self._processes[(name, index)] = process
                code = process.wait()
                with self._lock:
                    self._processes.pop((name, index), None)
                result = _read(summary_dir / "result.json")
                result_dict = result if isinstance(result, dict) else None
                if code == 0 and result_dict is not None:
                    reward = _extract_reward(summary_dir, result_dict)
                    self._update(
                        name,
                        index,
                        state="done",
                        finished_at=time.time(),
                        status=result_dict.get("status"),
                        reward=reward,
                        error=_extract_result_error(result_dict),
                        rejudging_attempt=None,
                    )
                else:
                    current_cells = self._cells(name)
                    if not current_cells or index >= len(current_cells) or current_cells[index]["state"] == "cancelled":
                        self._update(name, index, rejudging_attempt=None)
                    else:
                        target_models = [
                            m for m in (config.get("judge_model"),) if m
                        ]
                        log_err = _extract_log_error(folder / f"{index:04d}.log", gw_dir, target_models)
                        err_msg = (
                            f"rejudge: {log_err}"
                            if log_err
                            else (
                                _extract_result_error(result_dict)
                                or f"rejudge_local_trial 退出码 {code}"
                            )
                        )
                        self._update(
                            name,
                            index,
                            state="done" if result_dict is not None else "failed",
                            finished_at=time.time(),
                            status=result_dict.get("status") if result_dict is not None else None,
                            error=err_msg,
                            rejudging_attempt=None,
                        )
            except Exception as error:  # noqa: BLE001
                log.write(f"\n!! rejudge {type(error).__name__}: {error}\n")
                self._update(
                    name,
                    index,
                    state="failed",
                    finished_at=time.time(),
                    error=str(error),
                    rejudging_attempt=None,
                )
            finally:
                if port is not None:
                    with self._lock:
                        self._reserved_ports.discard(port)

    def retry(self, name: str, *, indices: list[int] | None = None, lang: str = "en") -> dict:
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        with self._lock:
            config = _read(self.settings.experiments_dir / name / "config.json")
            if config is None:
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            cells = self._cells(name)
            if not cells:
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            retried = 0
            target_set = set(indices) if indices is not None else None
            for cell in cells:
                idx = int(cell["index"])
                if target_set is not None and idx not in target_set:
                    continue
                if cell["state"] in {"running", "compiling", "queued"}:
                    continue
                status_str = str(cell.get("status") or "")
                eligible = (
                    target_set is not None
                    or cell["state"] in {"failed", "cancelled"}
                    or status_str.endswith("_FAULTED")
                )
                if eligible:
                    cell.update(
                        state="queued",
                        error=None,
                        status=None,
                        reward=None,
                        finished_at=None,
                    )
                    retried += 1
            if retried == 0:
                raise PlatformError(t(lang, "err_nothing_to_retry"), 400)
            self._save_cells(name, cells)
        self._wake.set()
        return self.group(name, lang=lang)

    def delete(self, name: str, *, delete_trials: bool = True, lang: str = "en") -> dict:
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        folder = self.settings.experiments_dir / name
        to_cleanup: list[tuple[int, subprocess.Popen | None]] = []
        with self._lock:
            if not folder.is_dir():
                raise PlatformError(t(lang, "err_exp_not_found"), 404)
            cells = self._cells(name)
            for cell in cells:
                idx = int(cell["index"])
                process = self._processes.pop((name, idx), None)
                to_cleanup.append((idx, process))
            shutil.rmtree(folder, ignore_errors=True)
            gw_root = self.settings.state / "platform" / "gateways"
            if gw_root.is_dir():
                for gw in gw_root.glob(f"{name}-*"):
                    shutil.rmtree(gw, ignore_errors=True)
            if delete_trials:
                trials_folder = self.settings.trials_dir / name
                if trials_folder.is_dir():
                    shutil.rmtree(trials_folder, ignore_errors=True)
        for idx, process in to_cleanup:
            if self._launcher is not None:
                self._launcher.cleanup_cell(name, idx)
            else:
                _remove_cell_containers(name, idx)
            _terminate_process(process)
        if self.index is not None:
            self.index.delete_experiment(name)
        if callable(self.on_state_change):
            try:
                self.on_state_change()
            except Exception:
                pass
        if callable(self.on_delete_board):
            self.on_delete_board(name)
        return {"deleted": name}

    def group(self, name: str, *, lang: str = "en") -> dict:
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        config = _read(self.settings.experiments_dir / name / "config.json")
        if config is None:
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        raw_cells = self._cells(name)
        cells = [self._enrich_cell(name, config, c) for c in raw_cells]
        counts: dict[str, int] = {}
        rewards: list[float] = []
        scored = 0
        faulted = 0
        error_buckets: dict[str, list[int]] = {}
        for cell in cells:
            st = cell["state"]
            counts[st] = counts.get(st, 0) + 1
            if isinstance(cell.get("reward"), (int, float)):
                rewards.append(float(cell["reward"]))
            status_str = str(cell.get("status") or "")
            if status_str == "SCORED":
                scored += 1
            elif status_str.endswith("_FAULTED"):
                faulted += 1
            if cell.get("error") and (st == "failed" or status_str.endswith("_FAULTED") or status_str == "AGENT_FAILED"):
                key = str(cell["error"]).strip()
                error_buckets.setdefault(key, []).append(int(cell["index"]))
        state = "running" if counts.get("running") or counts.get("compiling") else (
            "queued" if counts.get("queued") else "done")
        error_groups = [
            {"message": msg, "count": len(idxs), "indices": idxs[:10]}
            for msg, idxs in sorted(error_buckets.items(), key=lambda kv: -len(kv[1]))
        ]
        summary = {
            "total": len(cells),
            "done": counts.get("done", 0),
            "scored": scored,
            "faulted": faulted,
            "failed": counts.get("failed", 0),
            "running": counts.get("running", 0),
            "compiling": counts.get("compiling", 0),
            "queued": counts.get("queued", 0),
            "cancelled": counts.get("cancelled", 0),
            "avg_reward": (sum(rewards) / len(rewards)) if rewards else None,
        }
        return {
            "name": name,
            "config": config,
            "cells": cells,
            "counts": counts,
            "state": state,
            "summary": summary,
            "error_groups": error_groups,
        }

    def _build_group_summary(self, name: str) -> dict:
        group = self.group(name)
        cfg = group["config"]
        summary = group["summary"]
        error_groups = group["error_groups"]
        return {k: group[k] for k in ("name", "counts", "state")} | {
            "submitted_at": cfg.get("submitted_at"),
            "comment": cfg.get("comment") or "",
            "trials": len(group["cells"]),
            "models": cfg["models"],
            "harnesses": cfg["harnesses"],
            "actor_model": cfg.get("actor_model") or "",
            "judge_model": cfg.get("judge_model") or "",
            "concurrency": cfg.get("concurrency") or 1,
            "collection": cfg.get("collection") or "",
            "tasks_count": len(cfg.get("tasks") or []),
            "scored": summary["scored"],
            "faulted": summary["faulted"],
            "failed": summary["failed"],
            "avg_reward": summary["avg_reward"],
            "last_error": error_groups[0]["message"] if error_groups else None,
        }

    def _sync_index(self) -> None:
        if self.index is None:
            return
        names = self._groups()
        self.index.prune_missing_experiments(set(names))
        for name in names:
            sig = self._exp_mtime_sig(name)
            cached = self.index.get_experiment_summary(name, expected_mtime_sig=sig)
            if cached is not None and cached.get("state") == "done":
                continue
            row = self._build_group_summary(name)
            self.index.upsert_experiment_summary(row, mtime_sig=sig, bump=False)

    def groups_page(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> tuple[list[dict], str | None]:
        if self.index is not None:
            self._sync_index()
            return self.index.list_experiments(limit=limit, cursor=cursor)
        rows = [self._build_group_summary(name) for name in self._groups()]
        rows.sort(key=lambda row: row.get("submitted_at") or 0, reverse=True)
        if limit is not None and limit > 0:
            return rows[:limit], None
        return rows, None

    def groups(self) -> list[dict]:
        rows, _ = self.groups_page()
        return rows

    def log(self, name: str, index: int, tail: int = 400, *, source: str = "cell", lang: str = "en") -> dict:
        if not NAME.fullmatch(name):
            raise PlatformError(t(lang, "err_exp_not_found"), 404)
        cell_path = self._cell_log_path(name, index)
        gw_path = self._gateway_dir(name, index) / "gateway.log"
        target = gw_path if source == "gateway" else cell_path
        try:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        return {
            "lines": lines[-tail:],
            "source": "gateway" if source == "gateway" else "cell",
            "has_gateway_log": gw_path.is_file(),
        }

    # -- scheduling -----------------------------------------------------

    def _loop(self) -> None:
        while True:
            self._wake.wait(timeout=5)
            self._wake.clear()
            try:
                self._schedule()
            except Exception as error:  # noqa: BLE001 - keep the runner alive
                print(f"experiment runner: {type(error).__name__}: {error}", flush=True)

    def _schedule(self) -> None:
        with self._lock:
            groups = self._groups()
            global_limit = self.settings.max_concurrent_trials
            per_model_limits = dict(self._per_model_concurrency)
            loaded: list[tuple[str, dict, list[dict], int]] = []
            total_active = 0
            active_by_model: dict[str, int] = {}
            for name in groups:
                config = _read(self.settings.experiments_dir / name / "config.json")
                if not isinstance(config, dict):
                    continue
                cells = self._cells(name)
                active = 0
                for c in cells:
                    if c["state"] in {"running", "compiling"}:
                        active += 1
                        model = str(c.get("model") or "")
                        if model:
                            active_by_model[model] = active_by_model.get(model, 0) + 1
                total_active += active
                loaded.append((name, config, cells, active))
            dirty: set[str] = set()
            # Unified round-robin across groups respecting global, per-group, and
            # per-model concurrency limits without head-of-line blocking when one
            # model is saturated and another model has queued work.
            active_by_group = {name: active for name, _, _, active in loaded}
            progressed = True
            while progressed and (global_limit is None or total_active < global_limit):
                progressed = False
                for name, config, cells, _ in loaded:
                    if global_limit is not None and total_active >= global_limit:
                        break
                    if active_by_group[name] >= config["concurrency"]:
                        continue
                    nxt = None
                    for c in cells:
                        if c["state"] != "queued":
                            continue
                        model = str(c.get("model") or "")
                        model_cap = per_model_limits.get(model)
                        if model_cap is not None and active_by_model.get(model, 0) >= model_cap:
                            continue
                        nxt = c
                        break
                    if nxt is None:
                        continue
                    nxt.update(state="compiling", started_at=time.time(), error=None)
                    active_by_group[name] += 1
                    total_active += 1
                    model = str(nxt.get("model") or "")
                    if model:
                        active_by_model[model] = active_by_model.get(model, 0) + 1
                    dirty.add(name)
                    progressed = True
                    threading.Thread(
                        target=self._run_cell, args=(name, config, dict(nxt)), daemon=True
                    ).start()
            for name, _, cells, _ in loaded:
                if name in dirty:
                    self._save_cells(name, cells)

    def _update(self, name: str, index: int, **fields) -> None:
        with self._lock:
            cells = self._cells(name)
            if not cells or index >= len(cells):
                return
            if cells[index]["state"] == "cancelled" and fields.get("state") not in (None, "cancelled"):
                fields.pop("state")
            cells[index].update(fields)
            self._save_cells(name, cells)
        self._wake.set()

    def _engine_image(self) -> str:
        if self.settings.engine_image:
            return self.settings.engine_image
        output = subprocess.run(["bash", str(self.settings.repo / "scripts/build_engine_image.sh")],
                                capture_output=True, text=True, check=True)
        image = output.stdout.strip().splitlines()[-1]
        self.settings.engine_image = image
        return image

    def compiled_task(self, root: Path, task_id: str, log) -> Path:
        image = self._engine_image()
        tag = image.rsplit(":", 1)[-1]
        target = self.settings.compiled_dir / tag / root.name / task_id
        lock = self._compiles.setdefault(str(target), threading.Lock())
        with lock:
            if (target / "task").is_dir():
                return target / "task"
            if target.exists():
                subprocess.run(["rm", "-rf", str(target)], check=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            cache_root = self.settings.compiled_dir / tag / ".python-cache"
            cache_root.mkdir(parents=True, exist_ok=True)
            log.write(f"==> 编译任务 {task_id}（{image}）\n")
            log.flush()
            compile_cmd = (
                self._launcher.compile_command(root, task_id, target, image, cache_root)
                if self._launcher is not None
                else [
                    "bash",
                    str(self.settings.repo / "scripts/compile_registry_task.sh"),
                    str(root),
                    task_id,
                    str(target),
                    image,
                    "--python-cache-root",
                    str(cache_root),
                ]
            )
            process = subprocess.run(
                compile_cmd,
                stdout=log, stderr=subprocess.STDOUT,
            )
            if process.returncode != 0 or not (target / "task").is_dir():
                raise RuntimeError(f"任务编译失败（exit {process.returncode}），详见日志")
            return target / "task"

    def trial_config(self, name: str, config: dict, cell: dict, task_path: Path, port: int) -> dict:
        harness = HARNESSES[cell["harness"]]
        base_url = f"http://127.0.0.1:{port}"
        env = {"DESKTOP_MODEL_BASE_URL": base_url, "DESKTOP_MODEL_API_KEY": "${LIFEWORLD_MODEL_API_KEY}"}
        if harness.get("anthropic_env"):
            env = {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_API_KEY": "${LIFEWORLD_MODEL_API_KEY}",
                   "ANTHROPIC_AUTH_TOKEN": "${LIFEWORLD_MODEL_API_KEY}"}
            env.update({key: cell["model"] for key in harness["model_env"]})
        env.update(harness.get("env", {}))
        subdir = f"{name}/{cell['task']}/{cell['harness']}" + ("" if len(config["models"]) == 1 else f"/{cell['model']}")
        trial = {
            "task": {"path": str(task_path)},
            "trial_name": f"{name}-{cell['index']:04d}",
            "trials_dir": str(self.settings.trials_dir),
            "artifact_subdir": subdir,
            "upload_agent_logs_for_verifier": True,
            "agent": {
                "import_path": harness["import_path"],
                "model_name": cell["model"],
                "override_timeout_sec": float(config["agent_timeout_sec"]),
                "override_setup_timeout_sec": 1800.0,
                "kwargs": {"working_directory": "/home/user/Documents", **harness["kwargs"]},
                "env": env,
            },
            "interaction": {"mode": "agent", "user_mode": "simulator", "evaluation_mode": "verifier",
                            "interface": "gui", "bind_host": "127.0.0.1",
                            "shell_working_directory": "/home/user/Documents"},
            "environment": {
                "import_path": "harbor.environments.lifeworld:LifeWorldLocalEnvironment",
                "delete": True,
                "kwargs": {
                    "host_command_timeout_sec": 1800, "default_exec_timeout_sec": 36000,
                    "cua_ready_timeout_sec": 900, "require_desktop": True,
                    "desktop_recording": {"enabled": config["record_video"], "required": False, "fps": 6,
                                          "max_width": 1280, "crf": 30, "stop_timeout_sec": 30,
                                          "terminal_panel": True, "terminal_width": 720,
                                          "terminal_columns": 82, "terminal_rows": 32,
                                          "composition_timeout_sec": 1800, "live_preview_interval_sec": 2.0},
                    "min_free_gb": 20, "os_type": "linux", "cua_port": 5000, "cua_user": "user",
                    "transfer": "cua", "cua_bridge_command": "/usr/local/bin/xdg-desktop-bridge",
                    "engine_image": self._engine_image(),
                    "engine_task_artifact_root": str(self.settings.state / "task-artifacts"),
                    "engine_gateway_host_mode": "preserve", "engine_gateway_scheme": "http",
                    "engine_env": {"LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine"},
                    "engine_ready_timeout_sec": 1200,
                    "browser_command": ["chromium", "--start-maximized", "--no-first-run",
                                        "--no-default-browser-check", "--disable-background-networking",
                                        "--disable-component-update", "--disable-default-apps",
                                        "--disable-translate", "--app={url}"],
                    **(
                        {
                            "native_bundle": {
                                "url": "file://" + str(self.settings.bundle),
                                "sha256": self.settings.bundle.name.split(".")[0],
                            }
                        }
                        if self.settings.bundle is not None
                        else {}
                    ),
                    "native_host_lifetime_sec": 100800, "native_memory_mb": 6144,
                    "engine_task_total_max_bytes": 2147483648,
                    "actor_model_service": {"base_url": base_url, "model": config["actor_model"], "protocol": "anthropic"},
                    "judge_model_service": {"base_url": base_url, "model": config["judge_model"], "protocol": "openai"},
                    "engine_gateway_image": "nginx:1.27-alpine",
                    "actor_model_profiles": {}, "user_mode": "simulator", "evaluation_mode": "verifier",
                    "engine_task_files": ["lifeworld-engine"],
                    "desktop_recording_source": "experiment", "engine_backend": "docker",
                },
            },
            "verifier": {"disable": False},
            "artifacts": [{"source": "/home/user/Documents", "destination": "pc/Documents"},
                          {"source": "/home/user/Downloads", "destination": "pc/Downloads"}],
        }
        if self._launcher is not None:
            trial = self._launcher.patch_trial_config(
                trial, name=name, config=config, cell=cell, task_path=task_path, port=port
            )
        return trial

    def _allocate_port(self) -> int:
        with self._lock:
            for _ in range(128):
                port = free_port()
                if port not in self._reserved_ports:
                    self._reserved_ports.add(port)
                    return port
            raise RuntimeError("无法分配空闲本地模型网关端口")

    def _run_cell(self, name: str, config: dict, cell: dict) -> None:
        folder = self.settings.experiments_dir / name / "cells"
        folder.mkdir(parents=True, exist_ok=True)
        index = cell["index"]
        port: int | None = None
        with (folder / f"{index:04d}.log").open("a", encoding="utf-8") as log:
            try:
                if self._launcher is None and (self.settings.bundle is None or not self.settings.bundle.is_file()):
                    raise RuntimeError("没有配置 guest runtime bundle（--bundle）")
                task = self.compiled_task(Path(config["package_root"]), cell["task"], log)
                port = self._allocate_port()
                trial = self.trial_config(name, config, cell, task, port)
                path = folder / f"{index:04d}.trial.json"
                _write(path, trial)
                trial_dir = Path(trial["trials_dir"]) / trial["artifact_subdir"]
                self._update(name, index, state="running", trial_dir=str(trial_dir))
                log.write(f"==> 开始 trial {trial['artifact_subdir']}\n")
                log.flush()
                trial_cmd = (
                    self._launcher.trial_command(
                        path, self.settings.models, self.settings.credentials
                    )
                    if self._launcher is not None
                    else [
                        "bash",
                        str(self.settings.repo / "scripts/run_local_trial.sh"),
                        str(path),
                        str(self.settings.models),
                        str(self.settings.credentials),
                    ]
                )
                process = subprocess.Popen(
                    trial_cmd,
                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    env={**os.environ, "LIFEWORLD_STATE": str(self.settings.state),
                         "LIFEWORLD_GATEWAY_PORT": str(port),
                         "LIFEWORLD_GATEWAY_DIR": str(self.settings.state / "platform" / "gateways" / f"{name}-{index:04d}"),
                         "LIFEWORLD_CONTROLLER_NAME": _controller_name(name, index)},
                    start_new_session=True,
                )
                with self._lock:
                    self._processes[(name, index)] = process
                code = process.wait()
                with self._lock:
                    self._processes.pop((name, index), None)
                result = _latest_result(trial_dir)
                # I-9: Automatically resume frozen-evidence Judge continuation
                # when a trial ended in judge_scoring_pending, without ever
                # re-running the Agent or World Engine.
                auto_rejudge_passes = 0
                while (
                    result is not None
                    and auto_rejudge_passes < 2
                    and any(
                        isinstance(f, dict) and f.get("code") == "judge_scoring_pending"
                        for f in (result.get("failures") or [])
                    )
                ):
                    latest_dir = _latest_attempt_dir(trial_dir)
                    if not can_rejudge_attempt(latest_dir, include_complete=False):
                        break
                    auto_rejudge_passes += 1
                    log.write(
                        f"\n==> 自动续评冻结证据（第 {auto_rejudge_passes}/2 次）：{latest_dir}\n"
                    )
                    log.flush()
                    rejudge_cmd = (
                        self._launcher.rejudge_command(
                            latest_dir, self.settings.models, self.settings.credentials
                        )
                        if self._launcher is not None
                        else [
                            "bash",
                            str(self.settings.repo / "scripts/rejudge_local_trial.sh"),
                            str(latest_dir),
                            str(self.settings.models),
                            str(self.settings.credentials),
                        ]
                    )
                    rproc = subprocess.Popen(
                        rejudge_cmd,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        env={
                            **os.environ,
                            "LIFEWORLD_STATE": str(self.settings.state),
                            "LIFEWORLD_GATEWAY_PORT": str(port),
                            "LIFEWORLD_GATEWAY_DIR": str(
                                self.settings.state / "platform" / "gateways" / f"{name}-{index:04d}"
                            ),
                            "LIFEWORLD_CONTROLLER_NAME": _controller_name(name, index),
                        },
                        start_new_session=True,
                    )
                    with self._lock:
                        self._processes[(name, index)] = rproc
                    rproc.wait()
                    with self._lock:
                        self._processes.pop((name, index), None)
                    result = _latest_result(trial_dir)
                if result is not None:
                    self._update(
                        name,
                        index,
                        state="done",
                        finished_at=time.time(),
                        status=result.get("status"),
                        reward=_extract_reward(trial_dir, result),
                        error=_extract_result_error(result),
                    )
                else:
                    current_cells = self._cells(name)
                    if not current_cells or index >= len(current_cells) or current_cells[index]["state"] == "cancelled":
                        pass
                    else:
                        target_models = [
                            m for m in (cell.get("model"), config.get("actor_model"), config.get("judge_model")) if m
                        ]
                        extracted = _extract_log_error(
                            folder / f"{index:04d}.log",
                            self._gateway_dir(name, index),
                            target_models,
                        )
                        err_msg = extracted or f"run_local_trial 退出码 {code}，没有产生 result.json"
                        self._update(name, index, state="failed", finished_at=time.time(), error=err_msg)
            except Exception as error:  # noqa: BLE001 - recorded on the cell
                log.write(f"\n!! {type(error).__name__}: {error}\n")
                self._update(name, index, state="failed", finished_at=time.time(), error=str(error))
            finally:
                if port is not None:
                    with self._lock:
                        self._reserved_ports.discard(port)
