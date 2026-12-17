"""Local single-machine evaluation board backed by TrialStore and local experiment state.

Provides the full Evaluation Board API (/api/evaluation, /api/evaluation/experiments)
compatible with the rich matrix, leaderboard, and run-statistics frontend:
- Persistent selection (<state>/platform/evaluation_board.json) with revision CAS
- Automatic enrollment when an experiment is submitted with publish_board=True
- Discovery of both platform-submitted experiments and standalone/CLI trial folders
- Multi-attempt cohort & retry accounting, cost & simulated world-money aggregation
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
from statistics import fmean
import threading
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..experiments import PlatformError
from ..rejudge import can_rejudge_attempt
from ..trials import TrialStore, _HARNESS_LABELS, _task_id
from . import world_money
from .cost import combine, load_prices, mean_cost
from .evaluation_metrics import (
    cached_attempt_accounting as attempt_accounting,
    cached_project_trial as project_trial,
)
from .evaluation_outcome import compact_verifier_result
from .experiment_statistics import cohorts, summarize

_HARNESSES = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "opencode": "OpenCode",
    "openhands-sdk": "OpenHands",
    "openclaw": "OpenClaw",
    "dsh": "DeepSeek Harness",
}
_FIELDS = ("experiment_ids", "hidden_task_ids", "hidden_model_ids")
_BOARD_ID = "local"


class EvaluationSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    experiment_ids: list[str] = Field(max_length=200)
    hidden_task_ids: list[str] = Field(max_length=2000)
    hidden_model_ids: list[str] = Field(max_length=2000)

    @field_validator(*_FIELDS)
    @classmethod
    def identifiers(cls, values):
        if any(not value.strip() or len(value) > 512 for value in values):
            raise ValueError("Identifiers must be non-empty and <= 512 chars")
        return list(dict.fromkeys(values))


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _number(value) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _iso_utc(value: Any, fallback_path: Path | None = None) -> str:
    if isinstance(value, (int, float)) and math.isfinite(value):
        return datetime.fromtimestamp(value, tz=UTC).isoformat()
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except ValueError:
            pass
    if fallback_path is not None:
        try:
            return datetime.fromtimestamp(fallback_path.stat().st_mtime, tz=UTC).isoformat()
        except OSError:
            pass
    return datetime.now(UTC).isoformat()


def _order(row: dict) -> tuple[datetime, str]:
    dt = datetime.fromisoformat(row["created_at"])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC), str(row["id"])


def _trial_state(result: dict, lifecycle: dict) -> str:
    status = result.get("status") or result.get("trial_status")
    if isinstance(status, str) and status:
        if status in {"SCORED", "UNSCORED"}:
            return "completed"
        if status in {"ABANDONED", "EXPIRED"}:
            return "closed"
        return "failed"
    if result.get("finished_at"):
        return "completed"
    expires = lifecycle.get("heartbeat_expires_at")
    if isinstance(expires, str) and expires:
        try:
            if datetime.fromisoformat(expires.replace("Z", "+00:00")) > datetime.now(UTC):
                phase = lifecycle.get("phase") or lifecycle.get("current_phase")
                if phase == "verification":
                    return "verifying"
                return "running"
        except ValueError:
            pass
    return "running" if not lifecycle else "failed"


def _normalize_verifier_result(result: dict, score_breakdown: dict) -> dict | None:
    vr = result.get("verifier_result")
    if isinstance(vr, dict):
        rewards = vr.get("rewards")
        if isinstance(rewards, dict) and rewards.get("lifeworld_score") is None and rewards.get("reward") is not None:
            vr = {**vr, "rewards": {**rewards, "lifeworld_score": rewards["reward"]}}
        return vr
    if isinstance(score_breakdown.get("normalized_score"), (int, float)):
        return {
            "rewards": {"lifeworld_score": score_breakdown["normalized_score"]},
            "score_breakdown": score_breakdown,
        }
    return None


_WORLD_DEADLINE_CACHE: dict[str, tuple[int, str | None]] = {}


def _world_deadline_at(task_path: str, attempt_dir: Path) -> str | None:
    """Resolve the task's world_deadline_at from compiled task metadata or idle snapshots."""
    if task_path:
        base = Path(task_path)
        for candidate, keys in (
            (base / ".lifeworld-controller.json", ("agent_runtime", "world_deadline_at")),
            (base / "lifeworld-build.json", ("controller", "agent_runtime", "world_deadline_at")),
            (base / ".lifeworld-authoring" / "time-contract.json", ("world_deadline_at",)),
        ):
            try:
                mtime = candidate.stat().st_mtime_ns
            except OSError:
                continue
            cache_key = str(candidate)
            cached = _WORLD_DEADLINE_CACHE.get(cache_key)
            if cached is not None and cached[0] == mtime:
                if cached[1]:
                    return cached[1]
                continue
            cur: Any = _read_json(candidate)
            for key in keys:
                cur = cur.get(key) if isinstance(cur, dict) else None
            value = cur.strip() if isinstance(cur, str) and cur.strip() else None
            _WORLD_DEADLINE_CACHE[cache_key] = (mtime, value)
            if value:
                return value

    # Fallback when the compiled task directory is unavailable: derive UTC deadline
    # from the first snapshot in agent/world-idle.jsonl (epoch_ns + world_deadline_ns).
    idle_log = attempt_dir / "agent" / "world-idle.jsonl"
    try:
        with idle_log.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                snap = rec.get("snapshot") if isinstance(rec, dict) else None
                clock = snap.get("clock") if isinstance(snap, dict) else None
                epoch_ns = snap.get("epoch_ns") if isinstance(snap, dict) else None
                dl_ns = clock.get("world_deadline_ns") if isinstance(clock, dict) else None
                if (
                    isinstance(epoch_ns, int)
                    and isinstance(dl_ns, int)
                    and epoch_ns > 0
                    and dl_ns > 0
                ):
                    return datetime.fromtimestamp((epoch_ns + dl_ns) / 1e9, tz=UTC).isoformat()
                break
    except (OSError, ValueError, OverflowError):
        pass
    return None


def _attempt_row(
    attempt_dir: Path,
    *,
    root_trial_dir: Path,
    experiment_id: str,
    store_id: str,
    attempt_index: int,
    retry_root_id: str | None,
    retry_of: str | None,
    trials_root: Path,
) -> dict:
    config = _read_json(attempt_dir / "config.json")
    result = _read_json(attempt_dir / "result.json")
    lifecycle = _read_json(attempt_dir / "lifecycle.json")
    score_breakdown = _read_json(attempt_dir / "score-breakdown.json")

    agent = config.get("agent") if isinstance(config.get("agent"), dict) else {}
    task_cfg = config.get("task") if isinstance(config.get("task"), dict) else {}
    identity = lifecycle.get("identity") if isinstance(lifecycle.get("identity"), dict) else {}

    trial_id = (
        result.get("trial_name")
        or identity.get("trial_name")
        or config.get("trial_name")
        or f"{store_id}-a{attempt_index}"
    )
    relative = root_trial_dir.relative_to(trials_root)
    task_id = _task_id(str(task_cfg.get("path") or ""), result or identity) or (
        relative.parts[-2] if len(relative.parts) > 1 else relative.parts[-1]
    )
    harness_cls = str(agent.get("import_path") or agent.get("name") or "").rsplit(":", 1)[-1]
    harness = _HARNESS_LABELS.get(harness_cls, harness_cls or "unknown")
    model = str(agent.get("model_name") or "unknown")
    created_at = _iso_utc(
        result.get("started_at") or lifecycle.get("started_at"),
        fallback_path=attempt_dir / "config.json",
    )
    state = _trial_state(result, lifecycle)
    status = result.get("status") or result.get("trial_status")
    verifier_result = _normalize_verifier_result(result, score_breakdown)

    return {
        "id": str(trial_id),
        "store_id": store_id,
        "experiment_id": experiment_id,
        "execution_mode": "agent",
        "package_id": task_id,
        "case_id": task_id,
        "case_title": task_id,
        "model_name": model,
        "agent_name": harness,
        "created_at": created_at,
        "state": state,
        "trial_status": status,
        "trial_failures": result.get("failures") if isinstance(result.get("failures"), list) else [],
        "verifier_result": verifier_result,
        "agent_result": result.get("agent_result") if isinstance(result.get("agent_result"), dict) else None,
        "trial_dir": str(attempt_dir.resolve()),
        "artifact_subdir": str(relative),
        "attempt_index": attempt_index,
        "retry_root_id": retry_root_id or str(trial_id),
        "retry_of": retry_of,
        "submitted_by": "local",
        "lifecycle_phase": lifecycle.get("phase") or lifecycle.get("current_phase"),
        "phase_started_at": lifecycle.get("phase_started_at"),
        "phase_deadline_at": lifecycle.get("phase_deadline_at"),
        "world_deadline_at": _world_deadline_at(str(task_cfg.get("path") or ""), attempt_dir),
    }


def leaderboard(cells: list[dict], hidden_tasks: set[str], hidden_models: set[str]) -> list[dict]:
    """Average latest scored cells only; missing scores are never invented zeros."""
    models: dict[str, list[dict]] = defaultdict(list)
    for cell in cells:
        if cell["task_id"] not in hidden_tasks and cell["model_id"] not in hidden_models:
            models[cell["model_id"]].append({**cell["trial"], "harness_id": cell.get("harness_id")})
    rows = []
    for model, trials in models.items():
        scored = [trial for trial in trials if _number(trial.get("score"))]

        def mean(field: str):
            values = [trial[field] for trial in scored if _number(trial.get(field))]
            return fmean(values) if values else None

        tokens = [
            trial["tokens"]
            for trial in scored
            if trial.get("tokens_complete") is True and _number(trial.get("tokens"))
        ]
        money = world_money.mean(scored)
        money_by_harness: dict[Any, list[dict]] = defaultdict(list)
        for trial in scored:
            money_by_harness[trial.get("harness_id")].append(trial)
        completed = [trial for trial in trials if trial.get("state") == "completed"]
        by_harness: dict[Any, list[Any]] = defaultdict(list)
        for trial in completed:
            by_harness[trial.get("harness_id")].append(trial.get("cost"))
        rows.append(
            {
                "model_id": model,
                "label": model,
                "mean_score": mean("score"),
                "mean_tokens": fmean(tokens) if tokens else None,
                "mean_world_elapsed_seconds": mean("world_elapsed_seconds"),
                "mean_world_money": world_money.single(money),
                "world_money": money,
                "world_money_by_harness": {
                    str(harness): world_money.mean(items)
                    for harness, items in sorted(money_by_harness.items(), key=lambda item: str(item[0]))
                },
                "mean_cost": mean_cost(trial.get("cost") for trial in completed),
                "mean_cost_by_harness": {
                    str(harness): mean_cost(costs)
                    for harness, costs in sorted(by_harness.items(), key=lambda item: str(item[0]))
                },
            }
        )
    rows.sort(key=lambda row: (row["mean_score"] is None, -(row["mean_score"] or 0), row["model_id"]))
    rank, previous = 0, None
    for index, row in enumerate(rows, 1):
        score = row["mean_score"]
        if score is None:
            row["rank"] = None
        else:
            if score != previous:
                rank = index
            row["rank"] = rank
            previous = score
    return rows


class LocalEvaluationBoard:
    """Single-machine evaluation board with persistent selection & full metric projection."""

    def __init__(self, state_dir: Path, trials: TrialStore, runner, index=None):
        self.state_dir = Path(state_dir).resolve()
        self.board_path = self.state_dir / "platform" / "evaluation_board.json"
        self.trials = trials
        self.runner = runner
        self.index = index
        self._lock = threading.RLock()
        self._snapshot_cache: tuple[tuple[Any, ...], float, bool, dict] | None = None

    def invalidate_cache(self) -> None:
        with self._lock:
            self._snapshot_cache = None

    @staticmethod
    def _attempt_mtime_sig(adir: Path) -> str:
        parts: list[str] = []
        for fn in ("config.json", "result.json", "score-breakdown.json", "lifecycle.json"):
            try:
                st = (adir / fn).stat()
                parts.append(f"{fn}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append(f"{fn}:0:0")
        return "|".join(parts)

    def selection(self) -> dict:
        with self._lock:
            saved = _read_json(self.board_path)
            if not saved:
                return {"id": _BOARD_ID, "revision": 0, **{name: [] for name in _FIELDS}}
            return {
                "id": str(saved.get("id") or _BOARD_ID),
                "revision": int(saved.get("revision") or 0),
                **{name: list(saved.get(name) or []) for name in _FIELDS},
            }

    def add_experiment(self, experiment_id: str) -> None:
        """Auto-enroll an experiment submitted with publish_board=True."""
        if not experiment_id:
            return
        with self._lock:
            sel = self.selection()
            if experiment_id in sel["experiment_ids"]:
                return
            sel["experiment_ids"].append(experiment_id)
            sel["revision"] += 1
            _write_json(self.board_path, sel)
            self._snapshot_cache = None

    def remove_experiment(self, experiment_id: str) -> None:
        """Remove a deleted experiment from the board selection if present."""
        if not experiment_id:
            return
        with self._lock:
            sel = self.selection()
            if experiment_id not in sel["experiment_ids"]:
                return
            sel["experiment_ids"] = [x for x in sel["experiment_ids"] if x != experiment_id]
            sel["revision"] += 1
            _write_json(self.board_path, sel)
            self._snapshot_cache = None

    def _discover_experiments(self) -> tuple[dict[str, dict], dict[str, dict]]:
        """Discover all experiment groups (platform-submitted + standalone trial folders)."""
        groups: dict[str, dict] = {}
        rows: dict[str, dict] = {}

        # 1. Include platform-submitted experiment metadata first.
        for g in self.runner.groups():
            name = g["name"]
            groups[name] = {
                "id": name,
                "name": name,
                "created_at": _iso_utc(g.get("submitted_at")),
                "preview_ids": [],
            }

        # 2. Scan trials_dir for all root trials and their retry attempts.
        scanned = self.trials.scan()
        for store_id, root_trial_dir in sorted(scanned.items(), key=lambda kv: str(kv[1])):
            relative = root_trial_dir.relative_to(self.trials.root)
            exp_id = relative.parts[0] if len(relative.parts) > 1 else "standalone"
            if exp_id not in groups:
                groups[exp_id] = {
                    "id": exp_id,
                    "name": exp_id,
                    "created_at": _iso_utc(None, fallback_path=root_trial_dir),
                    "preview_ids": [],
                }
            # Collect root attempt + retry attempts under attempts/attempt-*
            attempt_entries: list[tuple[int, Path]] = [(1, root_trial_dir)]
            attempts_root = root_trial_dir / "attempts"
            if attempts_root.is_dir():
                numbered: list[tuple[int, Path]] = []
                for candidate in attempts_root.glob("attempt-*"):
                    if not (candidate / "config.json").is_file():
                        continue
                    suffix = candidate.name.removeprefix("attempt-")
                    if suffix.isdigit():
                        numbered.append((int(suffix), candidate))
                numbered.sort(key=lambda item: item[0])
                attempt_entries.extend(numbered)

            root_id: str | None = None
            prev_id: str | None = None
            for idx, adir in attempt_entries:
                mtime_sig = self._attempt_mtime_sig(adir) if self.index is not None else ""
                candidate_id = f"{store_id}:a{idx}"
                cached_row = (
                    self.index.get_cached_attempt(candidate_id, expected_mtime_sig=mtime_sig)
                    if self.index is not None
                    else None
                )
                if cached_row is not None:
                    row = cached_row
                else:
                    row = _attempt_row(
                        adir,
                        root_trial_dir=root_trial_dir,
                        experiment_id=exp_id,
                        store_id=store_id,
                        attempt_index=idx,
                        retry_root_id=root_id,
                        retry_of=prev_id,
                        trials_root=self.trials.root,
                    )
                    if self.index is not None:
                        is_term = row.get("state") in {"completed", "closed", "failed"}
                        self.index.upsert_attempt(
                            row,
                            mtime_sig=mtime_sig,
                            is_terminal=is_term,
                            cache_key=candidate_id,
                        )
                # Ensure unique key across all discovered attempts.
                row_id = row["id"]
                if row_id in rows:
                    row_id = f"{row_id}#{store_id[:8]}-{idx}"
                    row["id"] = row_id
                if root_id is None:
                    root_id = row_id
                    row["retry_root_id"] = row_id
                prev_id = row_id
                rows[row_id] = row
                groups[exp_id]["preview_ids"].append(row_id)

        # Refine created_at for folder-only groups from earliest trial if available.
        for g in groups.values():
            if g["preview_ids"]:
                earliest = min((rows[k]["created_at"] for k in g["preview_ids"] if k in rows), default=g["created_at"])
                if g["id"] not in {x["name"] for x in self.runner.groups()}:
                    g["created_at"] = earliest

        return groups, rows

    @staticmethod
    def _group_payload(group: dict, rows: dict[str, dict], costs=None, projected=None, accounting=None) -> dict:
        attempts = [rows[k] for k in dict.fromkeys(group["preview_ids"]) if k in rows]
        extra: dict[str, Any] = {}
        if costs is not None:
            extra["cost"] = combine(costs[row["id"]] for row in attempts)
        if projected is not None:
            extra["world_money"] = world_money.total(projected[k] for k in group["preview_ids"] if k in projected)
        if accounting is not None:
            extra["statistics"] = summarize(attempts, accounting)
            heads = cohorts(attempts)["cohorts"]["latest"]
            extra["world_money"] = world_money.total(accounting[row["id"]] for row in heads)
            extra["world_money_scope"] = "latest_per_logical_combination"
        return {
            "id": group["id"],
            "name": group["name"],
            "created_at": group["created_at"],
            "trial_count": cohorts(attempts)["logical_combinations"],
            "attempt_count": len(attempts),
            **extra,
        }

    def catalog(self) -> dict:
        groups, rows = self._discover_experiments()
        items = [self._group_payload(group, rows) for group in groups.values()]
        items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return {"experiments": items}

    def meta(self) -> dict:
        """Lightweight board selection & experiment index metadata without matrix projection."""
        sel = self.selection()
        return {
            "board": {name: sel[name] for name in ("id", "revision", *_FIELDS)},
            "index_revision": self.index.revision if self.index is not None else 0,
            "experiments": self.runner.groups(),
        }

    def save(self, payload: EvaluationSelection) -> dict:
        fields = {name: getattr(payload, name) for name in _FIELDS}
        with self._lock:
            current = self.selection()
            if payload.revision != current["revision"]:
                raise PlatformError("Board selection has changed; refresh and retry", 409)
            next_board = {"id": _BOARD_ID, "revision": current["revision"] + 1, **fields}
            self._snapshot_cache = None
            snap = self.snapshot(selection=next_board)
            _write_json(self.board_path, next_board)
            snap["board"] = next_board
            self._snapshot_cache = None
            return snap

    def snapshot(self, *, selection: dict | None = None, now: datetime | None = None) -> dict:
        import time as _time

        now = now or datetime.now(UTC)
        sel = selection or self.selection()
        board = {name: sel[name] for name in ("id", "revision", *_FIELDS)}
        exp_sigs = (
            tuple(self.runner._exp_mtime_sig(gid) for gid in board["experiment_ids"])
            if hasattr(self.runner, "_exp_mtime_sig")
            else ()
        )
        cache_key = (
            board["revision"],
            tuple(board["experiment_ids"]),
            tuple(board["hidden_task_ids"]),
            tuple(board["hidden_model_ids"]),
            self.index.revision if self.index is not None else 0,
            exp_sigs,
        )
        if selection is None:
            with self._lock:
                cached = self._snapshot_cache
                if cached is not None and cached[0] == cache_key:
                    cached_at, has_active, payload = cached[1], cached[2], cached[3]
                    if not has_active or (_time.monotonic() - cached_at) < 2.0:
                        return payload
        all_groups, all_rows = self._discover_experiments()

        selected_groups = [all_groups[gid] for gid in board["experiment_ids"] if gid in all_groups]
        raw: dict[str, dict] = {}
        memberships: dict[str, list[dict]] = defaultdict(list)
        for group in selected_groups:
            for key in group["preview_ids"]:
                if key in all_rows:
                    raw[key] = all_rows[key]
                    memberships[key].append(group)

        latest: dict[tuple[str, str, str], dict] = {}
        warnings: list[str] = []
        for row in raw.values():
            task, model, harness = row["package_id"], row["model_name"], row["agent_name"]
            identity = (task, model, harness)
            if identity not in latest or _order(row) > _order(latest[identity]):
                latest[identity] = row

        prices, _price_warning = load_prices()
        chosen = {row["id"] for row in latest.values()}
        group_heads = {
            row["id"]
            for group in selected_groups
            for row in cohorts([raw[k] for k in group["preview_ids"] if k in raw])["cohorts"]["latest"]
        }

        accounting = {
            row["id"]: attempt_accounting(
                row,
                trials_dir=self.trials.root,
                prices=prices,
                include_money=row["id"] in group_heads,
                **({"superseded": True} if row["id"] not in (group_heads | chosen) else {}),
            )
            for row in raw.values()
        }
        costs = {
            row["id"]: accounting[row["id"]]["cost"]
            for row in raw.values()
            if row["id"] not in chosen
        }
        chains: dict[str, list[str]] = defaultdict(list)
        for row in raw.values():
            chains[row.get("retry_root_id") or row["id"]].append(row["id"])

        hidden_tasks = set(board["hidden_task_ids"])
        hidden_models = set(board["hidden_model_ids"])
        tasks: dict[str, dict] = {}
        models: dict[str, dict] = {}
        harnesses: set[str] = set()
        cells: list[dict] = []
        projected: dict[str, dict] = {}

        runner_cells: dict[tuple[str, str, str, str], dict] = {}
        for group in selected_groups:
            gid = group["id"]
            for rcell in self.runner._cells(gid):
                runner_cells[(gid, str(rcell.get("task") or ""), str(rcell.get("harness") or ""), str(rcell.get("model") or ""))] = rcell

        for (task, model, harness), row in sorted(latest.items()):
            verdict = compact_verifier_result(row.get("verifier_result"))
            row_copy = {**row, "verifier_result": verdict}
            choices = memberships[row["id"]]
            group = next((g for g in choices if g["id"] == row.get("experiment_id")), choices[0])
            rcell = runner_cells.get((group["id"], task, harness, model))
            cell_index = int(rcell["index"]) if rcell is not None and rcell.get("index") is not None else None
            runner_state = str(rcell.get("state") or "") if rcell is not None else None
            rejudging_att = rcell.get("rejudging_attempt") if isinstance(rcell, dict) else None
            is_active = runner_state in {"running", "compiling", "queued"}
            att_num = int(row.get("attempt_index") or 1)
            trial_dir_path = Path(row["trial_dir"]) if row.get("trial_dir") else None
            trial = {
                "id": row["id"],
                "experiment_id": group["id"],
                "experiment_name": group["name"],
                "created_at": row["created_at"],
                "url": f"/runs/{quote(row['store_id'], safe='')}?attempt={att_num}",
                "state": row["state"],
                "attempt_index": att_num,
                "retry_of": row.get("retry_of"),
                "retry_root_id": row.get("retry_root_id", row["id"]),
                "cell_index": cell_index,
                "runner_state": runner_state,
                "rejudging": bool(is_active and isinstance(rejudging_att, int) and rejudging_att == att_num),
                "can_cancel": bool(cell_index is not None and is_active),
                "can_retry": bool(cell_index is not None and not is_active),
                "can_rejudge": bool(
                    cell_index is not None and not is_active and can_rejudge_attempt(trial_dir_path)
                ),
                **project_trial(row_copy, trials_dir=self.trials.root, now=now, prices=prices),
            }
            costs[row["id"]] = trial.get("cost") or combine([])
            chain = chains[trial["retry_root_id"]]
            trial["total_cost"] = combine(costs[k] for k in chain)
            trial["attempt_count"] = len(chain)
            attempt_items: list[dict] = []
            for chain_id in sorted(
                chain,
                key=lambda cid: (int(raw[cid].get("attempt_index") or 1), raw[cid]["created_at"]),
            ):
                arow = raw[chain_id]
                a_idx = int(arow.get("attempt_index") or 1)
                a_dir = Path(arow["trial_dir"]) if arow.get("trial_dir") else None
                a_proj = (
                    {k: v for k, v in trial.items() if k not in {"attempts", "total_cost", "attempt_count"}}
                    if chain_id == row["id"]
                    else {
                        "id": arow["id"],
                        "experiment_id": group["id"],
                        "experiment_name": group["name"],
                        "created_at": arow["created_at"],
                        "url": f"/runs/{quote(arow['store_id'], safe='')}?attempt={a_idx}",
                        "state": arow["state"],
                        "attempt_index": a_idx,
                        "retry_of": arow.get("retry_of"),
                        "retry_root_id": arow.get("retry_root_id", arow["id"]),
                        "cell_index": cell_index,
                        "runner_state": runner_state,
                        "rejudging": bool(is_active and isinstance(rejudging_att, int) and rejudging_att == a_idx),
                        "can_cancel": bool(cell_index is not None and is_active),
                        "can_retry": bool(cell_index is not None and not is_active),
                        "can_rejudge": bool(
                            cell_index is not None and not is_active and can_rejudge_attempt(a_dir)
                        ),
                        **project_trial(
                            {**arow, "verifier_result": compact_verifier_result(arow.get("verifier_result"))},
                            trials_dir=self.trials.root,
                            now=now,
                            prices=prices,
                        ),
                    }
                )
                a_proj["total_cost"] = trial["total_cost"]
                a_proj["attempt_count"] = trial["attempt_count"]
                attempt_items.append(a_proj)
            trial["attempts"] = attempt_items
            projected[row["id"]] = trial
            cells.append(
                {
                    "task_id": task,
                    "model_id": model,
                    "harness_id": harness,
                    "task_author": row.get("submitted_by") or "local",
                    "archive_path": row.get("trial_dir"),
                    "archived": None,
                    "trial": trial,
                }
            )
            tasks[task] = {"id": task, "label": row.get("case_title") or task, "hidden": task in hidden_tasks}
            models[model] = {"id": model, "label": model, "hidden": model in hidden_models}
            harnesses.add(harness)

        visible = [
            cell
            for cell in cells
            if cell["task_id"] not in hidden_tasks and cell["model_id"] not in hidden_models
        ]
        harness_order = list(_HARNESSES)
        payload = {
            "board": board,
            "experiments": [
                self._group_payload(group, raw, costs, projected, accounting)
                for group in selected_groups
            ],
            "tasks": list(tasks.values()),
            "models": list(models.values()),
            "harnesses": [
                {"id": name, "label": _HARNESSES.get(name, name)}
                for name in sorted(
                    harnesses,
                    key=lambda name: (harness_order.index(name) if name in harness_order else len(harness_order), name),
                )
            ],
            "cells": cells,
            "leaderboard": leaderboard(cells, hidden_tasks, hidden_models),
            "summary": {
                "selected_experiments": len(selected_groups),
                "total_tasks": len(tasks),
                "visible_tasks": sum(not row["hidden"] for row in tasks.values()),
                "total_models": len(models),
                "visible_models": sum(not row["hidden"] for row in models.values()),
                "visible_harnesses": len({cell["harness_id"] for cell in visible}),
                "visible_cells": len(visible),
                "running_count": sum(cell["trial"]["status"] == "running" for cell in visible),
                "ended_count": sum(
                    cell["trial"]["state"] in {"completed", "failed", "closed", "expired"}
                    for cell in visible
                ),
                "total_cost": combine(costs.values()),
                "statistics": summarize(list(raw.values()), accounting, separate_experiments=True),
                "world_money": world_money.total(cell["trial"] for cell in visible),
            },
            "updated_at": now.isoformat(),
            "warnings": warnings,
        }
        if selection is None:
            has_active = any(
                row.get("state") not in {"completed", "closed", "failed"}
                for row in raw.values()
            )
            with self._lock:
                self._snapshot_cache = (cache_key, _time.monotonic(), has_active, payload)
        return payload
