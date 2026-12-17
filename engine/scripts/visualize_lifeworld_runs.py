#!/usr/bin/env python3
"""visualize_lifeworld_runs.py — Browse & visualize LifeWorld Harbor job rollouts.

Given a Harbor jobs directory (e.g. world-engine/harbor/runs/jobs), builds:
  1. Browser page: a collapsible tree run → job → trial(task) with reward/model/
     tokens/steps; click a trial to open its detail page.
  2. Detail page:  per-trial episode timeline (agent analysis/message → tool
     calls → resulting observation), plus instruction + metrics + reward + final
     world state.

Consumes only the current Harbor trial contract:
  trial/
    config.json
    result.json
    verifier/{scorecard.json,world_state.json}
    agent/trajectory.json              # finalized ATIF
    agent/claude-code.events.jsonl     # live Claude Code events

Watch mode
----------
`--watch` rescans the jobs dir on an interval and regenerates the pages, so new
trial directories show up on their own. `--serve PORT` additionally runs a local
HTTP server for the generated site, which lets the browser page drop directories
from monitoring (✕ on a folder/trial) — the exclusion list is persisted to
`<jobs_dir>/.lifeviz_state.json` and skipped by every later scan. When the page
is opened from a plain static host instead (no API), ✕ degrades to hiding the
entry locally plus a "copy exclusion list" button you can paste into that file.

Usage:
    python3 scripts/visualize_lifeworld_runs.py <jobs_dir>
    python3 scripts/visualize_lifeworld_runs.py <jobs_dir> --watch --serve 8899
"""

import argparse
import base64
import hashlib
import html as html_mod
import json
import math
import os
import re
import shutil
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

STATE_FILENAME = ".lifeviz_state.json"

# Observations are shown in full; this only guards against a pathological file.
# Bound current terminal observations without silently switching formats.
MAX_TERMINAL_CHARS = 400000
MAX_INLINE_IMAGE_BYTES = 32 * 1024 * 1024
_IMAGE_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

# A trial with no result.json that hasn't written anything for this long is
# treated as dead rather than running (the pod usually vanishes silently).
STALE_AFTER_S = 15 * 60

# How an agent talks to its user. One command carries two speech acts and they
# have to be counted apart: asking hands a decision to the user, replying answers
# something the user already asked. `ask_user` remains a symlink to the same
# command, so a run that reached for the older name still counts.
_CHAT_USER_RE = re.compile(r"\b(?:chat_with_user|ask_user)\b")
_USER_MESSAGE_ORIGINS = {
    "user",
    "scheduled_task",
    "background_process",
    "harness_task",
    "actor",
    "platform_user",
    "initial_task",
    "native_session",
    "background_tool",
    "unknown",
}


def _user_message_origin(message, extra=None):
    del message  # Message wording cannot establish who sent it.
    origin = (extra or {}).get("message_origin")
    if origin in _USER_MESSAGE_ORIGINS:
        return origin
    # ATIF role=user is a transport role, not proof a human sent this input.
    return "unknown"


_CHAT_REPLY_RE = re.compile(r"(?<!\w)--reply\b")
# `--help`, `which`, and `command -v` name the tool without saying anything
# through it. Counting them as turns would show a conversation that never
# happened -- the last trial opened with exactly such a probe.
_CHAT_PROBE_RE = re.compile(r"(?<!\w)--help\b|\b(?:which|type|command\s+-v)\b")


def _chat_turns(episodes):
    """Count the messages an agent actually sent its user, by speech act.

    A bare invocation defaults to asking, so replies are counted directly and
    asks are whatever is left -- that way a new flag cannot silently fall out of
    both buckets.
    """

    asks = replies = 0
    for episode in episodes:
        for command in episode.get("commands") or []:
            text = (command or {}).get("keystrokes") or ""
            if not _CHAT_USER_RE.search(text) or _CHAT_PROBE_RE.search(text):
                continue
            if _CHAT_REPLY_RE.search(text):
                replies += 1
            else:
                asks += 1
    return asks, replies


def _native_user_message_count(trial_dir: Path) -> int:
    """Count committed proactive messages from the task's user Actor.

    The native delivery journal contains three receipts for one message
    (submitting, accepted, source acknowledged).  Counting rows therefore
    overstates the conversation.  ``native_accepted`` is the durable business
    receipt and the message id is the identity used for idempotency.
    """

    path = trial_dir / "agent" / "native-user-delivery.jsonl"
    if not path.is_file():
        return 0
    accepted: set[str] = set()
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (TypeError, json.JSONDecodeError):
                    continue
                if (
                    isinstance(row, dict)
                    and row.get("status") == "native_accepted"
                    and isinstance(row.get("message_id"), str)
                ):
                    accepted.add(row["message_id"])
    except OSError:
        return 0
    return len(accepted)


def _conversation_journal_rows(path):
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").split("\n"):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue  # Live mirror can end with a partially written row.
        if isinstance(row, dict):
            yield row


def _conversation_counts(trial_dir: Path, episodes) -> tuple[int, int]:
    """Count explicit questions and actual incoming user messages/answers.

    A tool result is one response even when AskUserQuestion batches questions.
    Count user deliveries from the owned journals, not every native user-role
    input: the harness also submits protocol reminders through that role.
    """
    asks, _ = _chat_turns(episodes)
    replies = _native_user_message_count(trial_dir)
    for filename, message_key, answer_key, identity_keys in (
        (
            "user-simulator.jsonl",
            "agent_message",
            "answer",
            ("session_id", "phase", "turn"),
        ),
        ("user-turns.jsonl", "assistant", "user", ("session_id", "turn_id")),
    ):
        seen = set()
        for row in _conversation_journal_rows(trial_dir / "agent" / filename):
            identity = tuple(row.get(key) for key in identity_keys)
            if identity in seen:
                continue
            seen.add(identity)
            message = row.get(message_key)
            if isinstance(message, str) and message.strip().startswith(
                "I need your input to continue: "
            ):
                asks += 1
            answer = row.get(answer_key)
            if isinstance(answer, str) and answer.strip():
                replies += 1
    for episode in episodes:
        for command in episode.get("commands") or []:
            if command.get("function_name") == "AskUserQuestion":
                asks += 1
                if command.get("answered"):
                    replies += 1
    return asks, replies


def human_size(n):
    for u in ["B", "KB", "MB", "GB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} TB"


def read_text(path, limit=200000):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[:limit]
    except Exception:
        return None


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def _token_count(value):
    """Return a non-negative integer token count, or None when unknown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return int(value)
    return None


def _normalise_usage(value) -> dict | None:
    """Normalise Anthropic/Claude Code usage spellings without guessing zeros."""
    if not isinstance(value, dict):
        return None

    def first(*names):
        for name in names:
            count = _token_count(value.get(name))
            if count is not None:
                return count
        return None

    input_tokens = first("input_tokens", "inputTokens")
    output_tokens = first("output_tokens", "outputTokens")
    cache_read = first("cache_read_input_tokens", "cacheReadInputTokens")
    cache_create = first("cache_creation_input_tokens", "cacheCreationInputTokens")
    cache_parts = [part for part in (cache_read, cache_create) if part is not None]
    cache_tokens = sum(cache_parts) if cache_parts else None
    cost = value.get("cost_usd", value.get("costUSD"))
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        cost = None
    if all(part is None for part in (input_tokens, output_tokens, cache_tokens, cost)):
        return None
    return {
        "input": input_tokens,
        "output": output_tokens,
        "cache": cache_tokens,
        "cost_usd": cost,
    }


def _sum_usage(rows) -> dict | None:
    rows = [row for row in rows if row]
    if not rows:
        return None
    result = {}
    for field in ("input", "output", "cache"):
        values = [row[field] for row in rows if row.get(field) is not None]
        result[field] = sum(values) if values else None
    costs = [row["cost_usd"] for row in rows if row.get("cost_usd") is not None]
    result["cost_usd"] = sum(costs) if costs else None
    return result


def _claude_session_usage(agent_dir: Path) -> tuple[dict | None, str | None]:
    """Read authoritative or live-deduplicated usage from Claude Code JSONL."""
    path = _latest_session_jsonl(agent_dir)
    if path is None:
        return None, None
    assistant_by_id: dict[str, dict] = {}
    completed_usage = None
    completed_cost = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for index, line in enumerate(stream):
                try:
                    row = json.loads(line)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(row, dict):
                    continue
                model_usage = row.get("modelUsage") or row.get("model_usage")
                if isinstance(model_usage, dict) and model_usage:
                    completed_usage = _sum_usage(
                        _normalise_usage(item)
                        for item in model_usage.values()
                        if isinstance(item, dict)
                    )
                    total_cost = row.get("total_cost_usd", row.get("totalCostUSD"))
                    if isinstance(total_cost, (int, float)) and not isinstance(
                        total_cost, bool
                    ):
                        completed_cost = total_cost
                    continue
                message = row.get("message")
                if row.get("type") == "assistant" and isinstance(message, dict):
                    usage = _normalise_usage(message.get("usage"))
                    if usage:
                        # Claude Code writes provisional assistant snapshots with
                        # output/cache counters set to zero. They are not usage
                        # receipts; accepting them makes a live page report a
                        # false zero until the gateway commits the call.
                        if path.name == "claude-code.events.jsonl" and not message.get(
                            "stop_reason"
                        ):
                            if usage.get("output") == 0:
                                usage["output"] = None
                            if usage.get("cache") == 0:
                                usage["cache"] = None
                        message_id = str(message.get("id") or row.get("uuid") or index)
                        assistant_by_id[message_id] = usage
                elif row.get("type") == "result":
                    usage = _normalise_usage(row.get("usage"))
                    if usage:
                        completed_usage = usage
                    total_cost = row.get("total_cost_usd", row.get("cost_usd"))
                    if isinstance(total_cost, (int, float)) and not isinstance(
                        total_cost, bool
                    ):
                        completed_cost = total_cost
    except OSError:
        return None, None
    usage = completed_usage or _sum_usage(assistant_by_id.values())
    if usage and completed_cost is not None:
        usage["cost_usd"] = completed_cost
    return usage, ("claude_result" if completed_usage else "claude_live")


def _trial_identity(result, trial_dir):
    """Run identity is independent of experiment/task/harness storage paths."""
    config = read_json(trial_dir / "config.json") or {}
    lifecycle = read_json(trial_dir / "lifecycle.json") or {}
    development = read_json(trial_dir / "development.json") or {}
    identities = {
        value
        for value in (
            result.get("trial_name"),
            config.get("trial_name"),
            (lifecycle.get("identity") or {}).get("trial_name"),
            development.get("preview_id"),
        )
        if isinstance(value, str) and value
    }
    if len(identities) > 1:
        return None
    return next(iter(identities)) if identities else trial_dir.name


def _trial_usage(result: dict, trial_dir: Path) -> tuple[dict, str | None]:
    """Prefer Harbor counters and fill only missing values from Claude."""
    agent_result = result.get("agent_result") or {}
    harbor = {
        "input": _token_count(agent_result.get("n_input_tokens")),
        "output": _token_count(agent_result.get("n_output_tokens")),
        "cache": _token_count(agent_result.get("n_cache_tokens")),
        "cost_usd": agent_result.get("cost_usd")
        if isinstance(agent_result.get("cost_usd"), (int, float))
        and not isinstance(agent_result.get("cost_usd"), bool)
        else None,
    }
    usage_error = (agent_result.get("metadata") or {}).get("model_usage_error")
    if usage_error:
        return {
            **dict.fromkeys(harbor),
            "usage_error": str(usage_error),
        }, "invalid_model_usage"
    session, source = _claude_session_usage(trial_dir / "agent")
    if session:
        for field in harbor:
            if harbor[field] is None:
                harbor[field] = session.get(field)
    harbor_has_tokens = any(
        _token_count(agent_result.get(name)) is not None
        for name in ("n_input_tokens", "n_output_tokens", "n_cache_tokens")
    )
    if harbor_has_tokens:
        source = "harbor" if session is None else "harbor+" + str(source)
    path = trial_dir / "model-usage.json"
    if not path.exists():
        return harbor, source
    ledger = read_json(path)
    token_fields = (
        "input_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "output_tokens",
    )
    valid = (
        isinstance(ledger, dict)
        and ledger.get("schema_id") == "lifeworld.model-usage"
        and ledger.get("trial") == _trial_identity(result, trial_dir)
        and ledger.get("principal") == "agent"
        and ledger.get("source") == "litellm_dump"
        and type(ledger.get("usage_complete")) is bool
        and type(ledger.get("cost_complete")) is bool
        and all(
            type(ledger.get(key)) is int and ledger[key] >= 0
            for key in ("provider_attempts", "unmeasured_provider_attempts")
        )
        and type(ledger.get("unknown_requests")) is int
        and ledger["unknown_requests"] >= 0
        and all(
            ledger.get(key) is None or type(ledger[key]) is int and ledger[key] >= 0
            for key in token_fields
        )
        and all(key in ledger for key in (*token_fields, "cost_usd"))
        and (
            ledger["cost_usd"] is None
            or type(ledger["cost_usd"]) in {int, float}
            and math.isfinite(ledger["cost_usd"])
            and ledger["cost_usd"] >= 0
        )
    )
    if not valid:
        return {
            **dict.fromkeys(harbor),
            "usage_error": "Invalid model-usage.json",
        }, "invalid_model_usage"
    cache_parts = [
        ledger[key]
        for key in ("cache_read_tokens", "cache_creation_tokens")
        if ledger[key] is not None
    ]
    return {
        "input": ledger["input_tokens"],
        "output": ledger["output_tokens"],
        "cache": sum(cache_parts) if cache_parts else None,
        "cost_usd": ledger["cost_usd"],
        "usage_complete": ledger["usage_complete"],
        "unknown_requests": ledger["unknown_requests"],
        "cost_complete": ledger["cost_complete"],
        "provider_attempts": ledger["provider_attempts"],
        "unmeasured_provider_attempts": ledger["unmeasured_provider_attempts"],
    }, "litellm_dump"


# =============================================================================
# Data extraction
# =============================================================================


def _is_trial_dir(d: Path) -> bool:
    # A trial has its own agent/ or verifier/ subdir. A *job* dir also has a
    # result.json but no agent/verifier at its top level (those live in its
    # trial children), so keying on agent/verifier avoids mis-detecting jobs.
    return (d / "agent").is_dir() or (d / "verifier").is_dir()


_TRIAL_SUFFIX_RE = re.compile(r"__[A-Za-z0-9]{5,10}$")


def _load_current_scorecard(trial_dir: Path, result: dict):
    """Load the one current LifeWorld scorecard contract, if it exists.

    The same current scorecard is deliberately published at three lifecycle
    boundaries: the controller-owned final artifact, result.json, and the
    verifier artifact. Prefer the controller artifact because it contains
    failures merged after agent exit. An existing malformed artifact fails
    closed instead of silently falling through to another representation.
    """
    root_path = trial_dir / "score-breakdown.json"
    verifier_path = trial_dir / "verifier" / "scorecard.json"
    if root_path.exists():
        source = "score-breakdown.json"
        scorecard = read_json(root_path)
    else:
        embedded = (result.get("verifier_result") or {}).get("score_breakdown")
        if embedded is not None:
            source = "result.json · verifier_result.score_breakdown"
            scorecard = embedded
        elif verifier_path.exists():
            source = "verifier/scorecard.json"
            scorecard = read_json(verifier_path)
        else:
            return None, None, None
    if not isinstance(scorecard, dict):
        return None, source, "scorecard is not a JSON object"
    if scorecard.get("schema_id") != "lifeworld.scorecard":
        return None, source, "scorecard schema_id is not lifeworld.scorecard"
    required_fields = {
        "status",
        "valid",
        "failures",
        "truth_extraction",
        "truth",
        "components",
        "llm_judge",
        "rules",
        "aggregation",
    }
    missing = sorted(required_fields - set(scorecard))
    if missing:
        return None, source, "current scorecard is missing: " + ", ".join(missing)
    if scorecard["status"] not in {
        "SCORED",
        "AGENT_FAILED",
        "WORLD_ENGINE_FAULTED",
        "EVALUATOR_FAULTED",
        "MODEL_SERVICE_FAULTED",
        "EVIDENCE_FAULTED",
    }:
        return None, source, "scorecard has an unsupported status"
    return scorecard, source, None


def parse_trial(trial_dir: Path, *, include_details: bool = True) -> dict:
    """Read lifecycle metadata; load trajectory evidence only for a detail view."""
    # The physical trial identity is an absolute path.  Preview ids remain
    # routing/viewer identities, but the sidebar must tell an operator where
    # the evidence actually lives on CPFS.
    trial_dir = Path(trial_dir).resolve()
    info = {"name": trial_dir.name, "path": str(trial_dir)}

    result = read_json(trial_dir / "result.json") or {}
    lifecycle = read_json(trial_dir / "lifecycle.json") or {}
    # config.json is written when the trial is *launched*, so it is the only
    # metadata source available while a trial is still running.
    config = read_json(trial_dir / "config.json") or {}
    cfg_task = config.get("task") or {}
    cfg_agent = config.get("agent") or {}

    task_path = (result.get("task_id") or {}).get("path") or cfg_task.get("path")

    info["task_name"] = (
        result.get("task_name")
        or (Path(task_path).name if task_path else None)
        or _TRIAL_SUFFIX_RE.sub("", trial_dir.name)
    )
    ai = result.get("agent_info") or {}
    info["agent"] = (
        ai.get("name")
        or cfg_agent.get("name")
        or (lifecycle.get("identity") or {}).get("agent_name")
        or cfg_agent.get("import_path")
        or "?"
    )
    info["trial_started_at"] = result.get("started_at") or lifecycle.get("started_at")
    info["model"] = (
        (ai.get("model_info") or {}).get("name") or cfg_agent.get("model_name") or "?"
    )

    ar = result.get("agent_result") or {}
    meta = ar.get("metadata") or {}
    scorecard, scorecard_source, scorecard_error = _load_current_scorecard(
        trial_dir, result
    )
    info["scorecard"] = scorecard
    info["scorecard_source"] = scorecard_source
    info["scorecard_error"] = scorecard_error
    info["scorecard_status"] = (
        scorecard.get("status") if isinstance(scorecard, dict) else None
    )

    # reward
    vr = result.get("verifier_result") or {}
    reward = (vr.get("rewards") or {}).get("reward")
    if reward is None:
        reward_artifact = read_json(trial_dir / "verifier" / "reward.json")
        if isinstance(reward_artifact, dict):
            reward = reward_artifact.get("reward")
    info["reward"] = reward

    # The controller's final result owns lifecycle completion. Preview runs
    # intentionally disable scoring, so absence of a reward is not liveness.
    exc = result.get("exception_info")
    cancelled = isinstance(exc, dict) and exc.get("exception_type") == "CancelledError"
    failures = result.get("failures") or []
    outcome = result.get("status")
    # Budget endings are normal outcomes, not execution failures. Expose them
    # so the detail page labels the ending exactly as the evaluation board.
    info["termination_reasons"] = sorted(
        {
            row["code"]
            for row in failures
            if isinstance(row, dict)
            and row.get("owner") == "agent"
            and row.get("code") in {"world_deadline", "agent_timeout"}
        }
    )
    info["idle_s"] = None
    info["completion_source"] = None
    faulted = {
        "WORLD_ENGINE_FAULTED",
        "EVALUATOR_FAULTED",
        "MODEL_SERVICE_FAULTED",
        "EVIDENCE_FAULTED",
    }
    if (
        info["scorecard_status"] in faulted
        or outcome in faulted
        or any(
            isinstance(row, dict) and row.get("status") in faulted for row in failures
        )
        or (exc and not cancelled)
    ):
        info["status"] = "error"
        if exc:
            info["exception"] = (
                exc.get("exception_type") if isinstance(exc, dict) else str(exc)
            )
    elif outcome in {"ABANDONED", "EXPIRED"} or (
        cancelled and not failures and outcome != "AGENT_FAILED"
    ):
        info["status"] = "cancelled"
    elif info["scorecard_status"] in {"SCORED", "AGENT_FAILED"}:
        info["status"] = "completed"
        info["completion_source"] = "scorecard"
    elif failures or outcome == "AGENT_FAILED":
        info["status"] = "error"
    elif reward is not None:
        info["status"] = "completed"
        info["completion_source"] = "reward"
    elif (
        ended_duration := _duration(result.get("started_at"), result.get("finished_at"))
    ) is not None and ended_duration >= 0:
        info["status"] = "completed"
        info["completion_source"] = "trial_result"
    elif (trial_dir / "agent").is_dir():
        idle = _idle_seconds(trial_dir)
        info["idle_s"] = idle
        if _cancel_reason(trial_dir):
            info["status"] = "cancelled"
        elif idle is not None and idle > STALE_AFTER_S:
            info["status"] = "stale"
        else:
            info["status"] = "running"
    else:
        info["status"] = "unknown"
    info["completed_without_score"] = (
        info["status"] == "completed"
        and reward is None
        and info["scorecard_status"] is None
    )

    # duration
    ae = result.get("agent_execution") or {}
    info["started_at"] = ae.get("started_at")
    info["finished_at"] = ae.get("finished_at")
    info["duration_s"] = _duration(ae.get("started_at"), ae.get("finished_at"))
    info["duration_estimated"] = False
    info["duration_source"] = (
        "agent_execution" if info["duration_s"] is not None else None
    )
    info["duration_live_since"] = None
    development = read_json(trial_dir / "development.json")
    if isinstance(development, dict) and development.get("trial_name"):
        development.pop("build_url", None)
        info["development"] = development
        info["task_name"] = development["trial_name"]
        # The physical name stays unique even when two uploads share a name.
    if not include_details:
        # Indexing must not open episode journals, recordings, world snapshots,
        # model dumps, or task source trees (including for hidden runs).
        info.pop("scorecard", None)
        return info

    usage, usage_source = _trial_usage(result, trial_dir)
    info["n_input_tokens"] = usage["input"]
    info["n_output_tokens"] = usage["output"]
    info["n_cache_tokens"] = usage["cache"]
    info["cost_usd"] = usage["cost_usd"]
    info["token_source"] = usage_source
    info["usage_complete"] = usage.get("usage_complete")
    info["unknown_requests"] = usage.get("unknown_requests")
    info["usage_error"] = usage.get("usage_error")
    info["cost_complete"] = usage.get("cost_complete")
    info["provider_attempts"] = usage.get("provider_attempts")
    info["unmeasured_provider_attempts"] = usage.get("unmeasured_provider_attempts")
    info["recording"] = _load_desktop_recording(trial_dir)
    info["runtime_evidence"] = _runtime_evidence(trial_dir)

    # The engine origin includes opening history, if present. The compiled
    # task provides it before the verifier writes its terminal state.
    ws_path = trial_dir / "verifier" / "world_state.json"
    if ws_path.exists():
        info["world_state"] = read_json(ws_path)
    world_start = (info.get("world_state") or {}).get("world_start")
    info["world_start_source"] = "world_state" if _parse_iso(world_start) else None
    if not info["world_start_source"]:
        world_start = _task_world_start(task_path)
        info["world_start_source"] = "compiled_task" if world_start else None
    capture = read_json(trial_dir / "verifier" / "world_snapshot_capture.json")
    info["evidence_cut"] = None
    if (
        isinstance(capture, dict)
        and capture.get("schema_id") == "harbor.lifeworld-owner-snapshot-capture"
        and capture.get("status") == "complete"
        and isinstance(capture.get("world_time"), str)
    ):
        info["evidence_cut"] = {
            key: capture.get(key)
            for key in (
                "world_time",
                "world_sec",
                "event_offset",
                "commit_count",
                "last_commit_id",
                "sha256",
                "captured_at",
            )
        }

    # episodes
    execution_start = ae.get("started_at") or next(
        (
            row.get("occurred_at")
            for row in lifecycle.get("events", [])
            if row.get("phase") == "agent_execution"
        ),
        None,
    )
    info["world_runtime_start"] = _world_runtime_start(trial_dir)
    episodes = _load_episodes(
        trial_dir / "agent", info["world_runtime_start"], execution_start
    )
    info["episodes"] = episodes
    info["progress"] = _load_progress(trial_dir / "agent")
    info["n_episodes"] = meta.get("n_episodes", len(episodes))

    # World-panel figures. These come from the episodes, so unlike the verifier's
    # world_state.json they are available while the trial is still running.
    info["n_tool_calls"] = sum(len(e.get("commands") or []) for e in episodes)
    info["n_images"] = sum(len(e.get("images") or []) for e in episodes)
    info["n_ask_user"], info["n_reply_user"] = _conversation_counts(trial_dir, episodes)
    info["n_proactive_user"] = _native_user_message_count(trial_dir)
    info["world_time"] = next(
        (e["world_time"] for e in reversed(episodes) if e.get("world_time")), None
    )
    # Where the world's calendar started. The apps quote absolute dates at the
    # agent — a 9/28 departure, a 9/2 appointment — so the reader needs the
    # origin to judge whether any of them were ever reachable.
    info["world_start"] = world_start
    info["world_elapsed_s"] = next(
        (e["elapsed_s"] for e in reversed(episodes) if e.get("elapsed_s") is not None),
        None,
    )
    info.update(_world_simulation(info))

    # A running trial has no finished_at. Only the trusted recording lifecycle
    # is accepted as host-observed duration evidence.
    if info["duration_s"] is None:
        live, live_since = _recording_wall_duration(
            info["recording"], active=info["status"] == "running"
        )
        if live is not None:
            info["duration_s"] = live
            info["duration_estimated"] = True
            info["duration_source"] = "desktop_recording"
            info["duration_live_since"] = live_since

    # instruction: prefer the task source dir, else recover it from the system
    # prompt the agent was handed (works even before result.json exists).
    instr = read_text(Path(task_path) / "instruction.md") if task_path else None
    if not instr:
        instr = _instruction_from_prompt(trial_dir / "agent")
    info["instruction"] = instr or ""
    info["task_path"] = task_path or ""
    info["persona"] = _persona_summary(task_path)
    info["task_explanation"] = _task_explanation_reader()(task_path)
    return info


@lru_cache(maxsize=1)
def _task_explanation_reader():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lifeworld_trial_task_explanation",
        Path(__file__).with_name("trial_task_explanation.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.load_task_explanation


def _task_world_start(task_path):
    if not task_path:
        return None
    path = Path(task_path) / "environment" / "lifeworld-engine" / "task.json"
    return _compiled_world_start(str(path), _stat_pair(path))


@lru_cache(maxsize=128)
def _compiled_world_start(path, signature):
    # Task builds are immutable; include the stat for missing/updated fixtures.
    del signature
    task = read_json(path)
    if not isinstance(task, dict) or task.get("schema_id") != "lifeworld.task-package":
        return None
    opening = task.get("opening")
    world = task.get("world")
    if opening:
        start = opening.get("starts_at") if isinstance(opening, dict) else None
    else:
        start = world.get("epoch") if isinstance(world, dict) else None
    return start if _parse_iso(start) else None


def _world_runtime_start(trial_dir):
    """Read the actual initial-input boundary, never estimate boot overhead."""
    bootstrap = read_json(trial_dir / "native-bootstrap.json")
    if bootstrap is not None:
        if bootstrap.get("schema_id") != "lifeworld.native-bootstrap":
            return None
        handoff = bootstrap.get("handoff")
    else:
        # Terminal capture contains the same native provider receipt. This is
        # also available in completed runs recorded before live publication.
        status = (
            read_json(trial_dir / "native-runtime-terminal/native-status.json") or {}
        )
        handoff = status.get("handoff")
    if not isinstance(handoff, dict):
        return None
    fields = (
        "world_start_ns",
        "world_ready_ns",
        "world_initial_input_ns",
        "initial_input_receipt",
    )
    if any(type(handoff.get(key)) is not int or handoff[key] < 0 for key in fields):
        return None
    if (
        not handoff["world_start_ns"]
        <= handoff["world_ready_ns"]
        <= handoff["world_initial_input_ns"]
    ):
        return None
    try:
        return datetime.fromtimestamp(
            handoff["world_initial_input_ns"] / 1e9, tz=UTC
        ).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _world_simulation(info):
    """Latest observed engine progress, independent of host duration/actions."""
    origin = _parse_iso(info.get("world_runtime_start"))
    candidates = []

    def add(value, source):
        moment = _parse_iso(value)
        if moment is not None and (origin is None or moment >= origin):
            candidates.append((moment, value, source))

    # A complete owner snapshot is the terminal boundary, not an estimate
    # derived from the last action or later host-side media packaging.
    add((info.get("evidence_cut") or {}).get("world_time"), "owner_snapshot")
    if not candidates:
        add((info.get("world_state") or {}).get("world_time"), "world_state")
        add((info.get("recording") or {}).get("world_time"), "native_desktop")
        for episode in info.get("episodes") or []:
            if episode.get("world_time_source") == "native_output":
                add(episode.get("world_time"), "native_output")
                add(episode.get("tool_result_world_time"), "native_tool_result")
    latest = max(candidates, key=lambda row: row[0]) if candidates else None
    return {
        "world_simulated_s": (latest[0] - origin).total_seconds()
        if latest and origin
        else None,
        "world_simulated_at": latest[1] if latest else None,
        "world_simulated_source": latest[2] if latest else None,
    }


def _recording_file(root: Path, value, suffix: str) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    if Path(value).name != value or not value.lower().endswith(suffix):
        return None
    try:
        resolved_root = root.resolve()
        candidate = (resolved_root / value).resolve()
        candidate.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    return candidate if candidate.is_file() else None


def _load_desktop_recording(trial_dir: Path) -> dict | None:
    root = trial_dir / "media" / "desktop"
    manifest = read_json(root / "recording.json")
    if manifest is None:
        config = read_json(trial_dir / "config.json") or {}
        options = (config.get("environment") or {}).get("kwargs") or {}
        recording = options.get("desktop_recording")
        if recording is False or (
            isinstance(recording, dict) and recording.get("enabled") is False
        ):
            return {"status": "disabled", "source": options.get("desktop_recording_source")}
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_id") != "lifeworld.desktop-recording"
    ):
        return None
    status = manifest.get("status")
    if status not in {"recording", "complete", "partial", "failed"}:
        return None
    raw_video = _recording_file(root, manifest.get("video"), ".mp4")
    composite_video = _recording_file(root, manifest.get("composite_video"), ".mp4")
    video = composite_video or raw_video
    poster = _recording_file(root, manifest.get("poster"), ".png")
    live_manifest = read_json(root / "live.json")
    if (
        not isinstance(live_manifest, dict)
        or live_manifest.get("schema_id") != "lifeworld.desktop-live-preview"
    ):
        live_manifest = {}
    live_preview = _recording_file(
        root,
        live_manifest.get("image") or manifest.get("live_preview"),
        ".png",
    )
    recording = {
        key: manifest.get(key)
        for key in (
            "status",
            "backend",
            "started_at",
            "finished_at",
            "duration_seconds",
            "width",
            "height",
            "fps",
            "codec",
            "bytes",
            "sha256",
            "error",
            "capture_gaps",
            "source_frame_count",
            "source_last_frame_offset_sec",
        )
    }
    source = live_manifest.get("source")
    if manifest.get("backend") == "native-desktop-sampling" and isinstance(
        source, dict
    ):
        ns, receipt = source.get("world_time_ns"), source.get("receipt")
        if type(ns) is int and ns >= 0 and type(receipt) is int and receipt >= 0:
            try:
                recording["world_time"] = datetime.fromtimestamp(
                    ns / 1e9, UTC
                ).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
    terminal_panel = manifest.get("terminal_panel")
    if isinstance(terminal_panel, dict):
        recording["terminal_panel"] = {
            key: terminal_panel.get(key)
            for key in (
                "status",
                "event_count",
                "width",
                "columns",
                "rows",
                "timing_source",
                "error",
            )
        }
    if video is not None:
        if status == "failed":
            # Playback availability and complete coverage are different facts.
            # Keep the original failure and never advertise an incomplete
            # recording as complete just because encoding succeeded.
            recording["status"] = "partial"
        recording["source_video"] = str(video)
        recording["video_name"] = video.name
        recording["layout"] = (
            "desktop_terminal" if composite_video is not None else "desktop"
        )
        if composite_video is not None:
            recording["width"] = manifest.get("composite_width")
            recording["height"] = manifest.get("composite_height")
            recording["bytes"] = manifest.get("composite_bytes")
            recording["sha256"] = manifest.get("composite_sha256")
    if poster is not None:
        recording["source_poster"] = str(poster)
        recording["poster_name"] = poster.name
    if live_preview is not None:
        recording["source_live_preview"] = str(live_preview)
        recording["live_preview_name"] = live_preview.name
        recording["live_status"] = live_manifest.get("status") or status
        recording["live_updated_at"] = live_manifest.get("updated_at")
        recording["live_error"] = live_manifest.get("error")
    return recording


def _duration(start, end):
    if not start or not end:
        return None
    a, b = _parse_iso(start), _parse_iso(end)
    if a and b:
        return (b - a).total_seconds()
    return None


def _recording_wall_duration(recording, *, active=True):
    if not isinstance(recording, dict):
        return None, None
    status = recording.get("status")
    duration = recording.get("duration_seconds")
    if status in {"complete", "partial"} and isinstance(duration, (int, float)):
        return max(0.0, float(duration)), None
    started_at = recording.get("started_at")
    started = _parse_iso(started_at)
    if status == "recording" and active and started is not None:
        return max(0.0, time.time() - started.timestamp()), started_at
    return None, None


_CANCEL_RE = re.compile(
    r"^Trial \S+ (cancelled|canceled|timed out|killed)\b.*$", re.M | re.I
)


def _cancel_reason(trial_dir: Path):
    """Harbor's own record that the trial was stopped rather than finishing."""
    log = read_text(trial_dir / "trial.log", limit=400000)
    if not log:
        return None
    m = None
    for m in _CANCEL_RE.finditer(log):
        pass  # keep the last one
    return m.group(0).strip() if m else None


def _idle_seconds(trial_dir: Path):
    """Seconds since anything in this trial was last written.

    Uses the handful of files a live trial touches rather than walking the whole
    directory, which would dominate scan time on CPFS.
    """
    agent = trial_dir / "agent"
    newest = 0.0
    for p in (
        trial_dir / "trial.log",
        agent / "trajectory.json",
        agent / "claude-code.events.jsonl",
        agent / "claude-code.txt",
        agent,
        trial_dir,
    ):
        newest = max(newest, _stat_pair(p)[0] / 1e9)
    newest = max(newest, _agent_dir_state(agent)[1] / 1e9)
    return (time.time() - newest) if newest else None



def _runtime_evidence(trial_dir):
    """Operator-only receipts; never infer successful work from a plan."""
    termination = None
    for relative in ("agent/agent-termination.json", "agent-termination.json"):
        path = trial_dir / relative
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 64000:
            value = read_json(path)
            if isinstance(value, dict):
                termination = {key: value[key] for key in
                    ("action", "source", "reason", "recorded_at")
                    if isinstance(value.get(key), str)}
                termination["file"] = relative
                break
    idle_path = trial_dir / "agent/world-idle.jsonl"
    idle = _idle_projection(str(idle_path), *_stat_pair(idle_path))
    snapshot = trial_dir / "verifier/world_snapshot.json"
    events = _world_event_projection(str(snapshot), *_stat_pair(snapshot))
    return {"source": "recorded_runtime_receipts", "termination": termination,
            "idle": idle, "world_events": events}


@lru_cache(maxsize=32)
def _idle_projection(path, _mtime, size):
    if not size:
        return {"available": False, "reason": "此版本没有封存等待区间回执。"}
    result = {"available": True, "source": "agent/world-idle.jsonl",
              "intervals": [], "warnings": []}
    starts, latest = {}, {}
    budget = min(size, 16 * 1024 * 1024)
    try:
        if Path(path).is_symlink():
            raise ValueError("等待回执不能是符号链接")
        with Path(path).open("rb") as stream:
            line_number = 0
            while budget > 0:
                raw = stream.readline(min(budget, 2 * 1024 * 1024 + 1))
                if not raw:
                    break
                budget -= len(raw)
                line_number += 1
                if not raw.endswith(b"\n"):
                    result["warnings"].append("等待回执存在不完整或超限行，未将其当作完整事件。")
                    break
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError):
                    result["warnings"].append("部分等待回执无法读取。")
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("fast_forward_id"), str):
                    continue
                identity = row["fast_forward_id"]
                snapshot = row.get("snapshot") or row.get("progress") or {}
                if not isinstance(snapshot, dict):
                    continue
                if row.get("state") == "FAST_FORWARD_STARTED":
                    starts[identity] = (snapshot, line_number)
                elif identity in starts:
                    latest[identity] = (row, snapshot, line_number)
        for identity, (row, snapshot, line_number) in latest.items():
            start, start_line = starts[identity]
            before, after = start.get("world_now_ns"), snapshot.get("world_now_ns")
            host = row.get("host_elapsed_ns")
            if not all(type(v) in (int, float) for v in (before, after, host)):
                continue
            epoch = snapshot.get("epoch_ns")
            item = {"id": identity, "state": row.get("state"),
                    "complete": row.get("state") != "FAST_FORWARD_HEARTBEAT",
                    "world_seconds": max(0, after - before) / 1e9,
                    "host_seconds": max(0, host) / 1e9,
                    "source_lines": [start_line, line_number]}
            if type(epoch) in (int, float):
                item["world_start"] = datetime.fromtimestamp((epoch + before) / 1e9, UTC).isoformat()
                item["world_end"] = datetime.fromtimestamp((epoch + after) / 1e9, UTC).isoformat()
            schedules = row.get("native_schedules")
            if isinstance(schedules, dict):
                item["schedule_coverage"] = schedules.get("coverage")
                item["active_schedule_count"] = len(schedules.get("active") or [])
            result["intervals"].append(item)
        result["world_seconds"] = sum(row["world_seconds"] for row in result["intervals"])
        result["host_seconds"] = sum(row["host_seconds"] for row in result["intervals"])
        result["complete"] = all(row["complete"] for row in result["intervals"])
        if size > 16 * 1024 * 1024:
            result["warnings"].append("仅读取前16 MiB等待回执；合计为已读取区间，不是完整运行时长。")
        return result
    except (OSError, ValueError, OverflowError) as error:
        return {"available": False, "reason": "等待回执读取失败：" + str(error)}


@lru_cache(maxsize=32)
def _world_event_projection(path, _mtime, size):
    if not size:
        return {"available": False, "reason": "尚无封存世界快照；不能据此推断没有世界事件。"}
    if size > 32 * 1024 * 1024:
        return {"available": False, "reason": "世界快照超过32 MiB预览上限；未读取事件摘要。"}
    try:
        if Path(path).is_symlink():
            raise ValueError("世界快照不能是符号链接")
        value = json.loads(Path(path).read_text())
        store = (value.get("kernel") or {}).get("event_store") or {}
        if value.get("schema_id") != "lifeworld.world-snapshot" or store.get("schema_id") != "lifeworld.event-store":
            raise ValueError("快照未包含受支持的持久事件记录")
        items, total = [], 0
        for commit in store.get("commits") or []:
            for event in commit.get("events") or []:
                if not isinstance(event, dict):
                    continue
                total += 1
                if len(items) >= 2000:
                    continue
                row = {key: event[key] for key in
                    ("event_id", "type", "datetime", "at_sec", "source", "aggregate_ref",
                     "commit_id", "causation_id", "parent_event_id") if key in event}
                row["initial"] = type(event.get("at_sec")) in (int, float) and event["at_sec"] <= (value.get("handoff_sec") or 0)
                payload = event.get("payload") or {}
                if not isinstance(payload, dict):
                    payload = {}
                if event.get("type") in {"CommunicationMessageQueued", "CommunicationMessageDelivered"}:
                    row["message"] = {key: payload[key] for key in
                        ("sender_ref", "recipient_ref", "channel", "thread_id", "message_id", "subject", "body")
                        if isinstance(payload.get(key), str)}
                if event.get("type") == "PluginTimerDue":
                    row["instance_id"] = payload.get("instance_id")
                if event.get("type") == "PluginStateUpdated":
                    records = []
                    for change in payload.get("changes") or []:
                        path_parts = change.get("path") or []
                        if len(path_parts) < 3 or path_parts[0] != "records":
                            continue
                        updated = change.get("value") or {}
                        data = updated.get("data", {}) if isinstance(updated, dict) else {}
                        record = {"operation": change.get("operation"), "path": path_parts,
                                  "fields": {key: data[key] for key in
                                      ("title", "status", "reference", "filename", "version")
                                      if isinstance(data.get(key), (str, int))}}
                        records.append(record)
                    if not records:
                        continue
                    row["records"] = records
                items.append(row)
        scheduler = ((value.get("kernel") or {}).get("scheduler") or {}).get("scheduled") or []
        pending = [{key: row[key] for key in ("schedule_id", "owner_system", "due_sec", "dedupe_key") if key in row}
                   for row in scheduler[:100] if isinstance(row, dict)]
        return {"available": True, "source": "verifier/world_snapshot.json#kernel.event_store",
                "items": items, "source_event_count": total, "truncated": total > 2000,
                "pending": pending, "captured_world_time": value.get("datetime"),
                "scope": "审查者视角的持久事件；不表示Agent已经观察，也不把待触发配置算作已发生。"}
    except (OSError, ValueError, TypeError) as error:
        return {"available": False, "reason": "世界事件摘要读取失败：" + str(error)}

def _persona_summary(task_path) -> dict:
    """Who the agent is acting for, from the task's own persona file.

    Task context rather than trial telemetry: the same instruction reads very
    differently for a 35-year-old designer than for someone filing their
    father's hospital claims, and that only lives in the persona.
    """
    if not task_path:
        return {}
    data = read_json(Path(task_path) / "environment" / "persona.json") or {}
    ident = data.get("identity") or {}
    out = {
        "name": ident.get("name") or data.get("persona_id") or "",
        "city": ident.get("city", ""),
        "age": ident.get("age", ""),
        "occupation": ident.get("occupation", ""),
    }
    return {k: v for k, v in out.items() if v not in ("", None)}


def _instruction_from_prompt(agent_dir: Path):
    """Recover the instruction from the current finalized ATIF contract."""
    trajectory = read_trajectory(agent_dir / "trajectory.json") or {}
    for step in trajectory.get("steps") or []:
        if (
            isinstance(step, dict)
            and step.get("source") == "user"
            and isinstance(step.get("message"), str)
            and step["message"].strip()
        ):
            return step["message"].strip()
    return None


def _load_episodes(agent_dir, world_start=None, execution_start=None):
    """Load the current ATIF snapshot or live Claude event contract."""
    if not agent_dir.is_dir():
        return []
    episodes = _load_atif_episodes(agent_dir / "trajectory.json")
    if not episodes:
        episodes = _load_claude_session_episodes(agent_dir)
    return _finalize_episodes(episodes, world_start, execution_start)


def _world_origin(eps: list, world_start: str | None):
    """Return the engine origin from its state or compiled task, or no value."""
    del eps
    return _parse_iso(world_start) if world_start else None


def _finalize_episodes(eps, world_start=None, execution_start=None):
    """Use source provenance for World time; host receipts only locate media."""
    started = _parse_iso(execution_start) or next(
        (
            _parse_iso(episode.get("recorded_at"))
            for episode in eps
            if _parse_iso(episode.get("recorded_at")) is not None
        ),
        None,
    )
    origin = _world_origin(eps, world_start)
    for episode in eps:
        recorded = _parse_iso(episode.get("recorded_at"))
        elapsed = (recorded - started).total_seconds() if recorded and started else None
        episode["wall_elapsed_s"] = (
            elapsed if elapsed is not None and elapsed >= 0 else None
        )
        if (
            episode.get("world_time_source") != "native_output"
            or _parse_iso(episode.get("world_time")) is None
            or not episode.get("native_source_id")
        ):
            episode["world_time"] = None
            episode["world_time_source"] = None
        episode["tick"] = None
        moment = _parse_iso(episode["world_time"]) if episode["world_time"] else None
        world_elapsed = (moment - origin).total_seconds() if moment and origin else None
        episode["elapsed_s"] = (
            world_elapsed if world_elapsed is not None and world_elapsed >= 0 else None
        )
    return eps


# ---- claude-code / ATIF trajectory.json ----


@lru_cache(maxsize=1)
def _progress_builder():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lifeworld_trajectory_progress",
        Path(__file__).with_name("trajectory_progress.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_progress


def _load_progress(agent_dir):
    try:
        return _progress_builder()(
            read_trajectory(agent_dir / "trajectory.json"), agent_dir
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return {
            "format": "key-progress-projection",
            "derived": True,
            "reversible": False,
            "available": False,
            "items": [],
            "warnings": ["关键进展投影无法读取此快照；其他显示格式仍可查看原记录。"],
        }


def read_trajectory(path: Path):
    """Read finalized ATIF or the current manual writer's durable step journal.

    Reading a live journal never checkpoints it, competes for the writer lock,
    or repeats desktop actions. An incomplete last line is still in flight.
    """
    journal = path.with_name("trajectory.journal.jsonl")
    if not journal.is_file():
        return read_json(path)
    steps = []
    with journal.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            row = json.loads(line)
            step = row["step"]
            if step.get("step_id") != len(steps) + 1:
                raise ValueError("manual journal has invalid step ordering")
            steps.append(step)
    return {"agent": {"name": "human"}, "steps": steps}


def _load_atif_episodes(traj_path: Path) -> list:
    """Normalise an ATIF trajectory (claude-code) into viewer episodes.

    ATIF splits one logical turn across several steps. Preserve that physical
    order while folding reasoning and visible assistant prose into the next
    tool/observation episode as analysis and plan respectively.
    """
    traj = read_trajectory(traj_path)
    if not isinstance(traj, dict):
        return []
    interactions = _interaction_reader()(traj, traj_path.parent)
    controller_timestamps = (traj.get("agent") or {}).get("name") in {
        "codex",
        "opencode",
        "openhands-sdk",
        "human",
    }
    receipt_times = {}
    needs_legacy_receipts = not controller_timestamps and any(
        isinstance(step, dict)
        and step.get("source") == "agent"
        and (step.get("extra") or {}).get("time_basis") != "world"
        for step in traj.get("steps") or []
    )
    if needs_legacy_receipts:
        path = _latest_session_jsonl(traj_path.parent)
        if path is not None:
            for row, timing in _claude_rows(path):
                if row.get("type") != "assistant":
                    continue
                for block in (row.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        receipt_times[block.get("id")] = timing.get("recorded_at")
    eps, pending_analysis, pending_plan = [], [], []
    pending_user_messages = []
    pending_clock = {}
    pending_steps = []
    pending_interaction = {}
    seen_initial_user = False

    def flush_text(*, complete=False):
        nonlocal pending_analysis, pending_plan, pending_user_messages, pending_steps, pending_interaction
        if not (pending_analysis or pending_plan or pending_user_messages):
            return
        eps.append(
            {
                "idx": len(eps),
                "analysis": "\n\n".join(pending_analysis),
                "plan": "\n\n".join(pending_plan),
                "commands": [],
                "source_step_id": pending_steps[-1] if pending_steps else pending_user_messages[-1].get("source_step_id") if pending_user_messages else None,
                "source_step_ids": list(pending_steps),
                "interaction": pending_interaction,
                "task_complete": complete,
                "raw_response": "",
                "terminal": "",
                "images": [],
                "ts": pending_clock.get("world_time"),
                **pending_clock,
                "at_unix": _parse_iso(pending_clock.get("recorded_at")).timestamp()
                if _parse_iso(pending_clock.get("recorded_at"))
                else None,
                "tool": None,
                "tool_error": False,
                "incoming_user_messages": pending_user_messages,
            }
        )
        pending_analysis, pending_plan, pending_user_messages = [], [], []
        pending_steps, pending_interaction = [], {}

    for s in traj.get("steps") or []:
        if not isinstance(s, dict):
            continue
        if s.get("source") == "user":
            # The first user step is the task instruction.  Later user steps
            # are real Actor/user turns (including proactive native delivery
            # and replies to AskUserQuestion) and belong beside the next agent
            # action instead of disappearing from the trajectory.
            if (
                not seen_initial_user
                and not eps
                and not pending_plan
                and not pending_analysis
            ):
                seen_initial_user = True
                continue
            seen_initial_user = True
            # A user turn is a conversation boundary. Do not merge dozens of
            # final replies into a single Plan after the last tool call.
            flush_text()
            user_extra = s.get("extra") or {}
            user_clock = _native_clock(
                s.get("timestamp"),
                user_extra.get("host_observed_at"),
                user_extra.get("native_source_id"),
            )
            pending_user_messages.append(
                {
                    "message": _strip_think(s.get("message") or ""),
                    "source_step_id": s.get("step_id"),
                    "origin": interactions.get(s.get("step_id"), {}).get("origin")
                    or _user_message_origin(s.get("message") or "", user_extra),
                    "evidence": interactions.get(s.get("step_id"), {}),
                    **user_clock,
                }
            )
            pending_clock = user_clock
            continue
        if s.get("source") != "agent":
            continue
        reasoning = _strip_think(s.get("reasoning_content") or "")
        msg = _strip_think(s.get("message") or "")
        calls = s.get("tool_calls") or []
        extra = s.get("extra") or {}
        interaction = interactions.get(s.get("step_id"), {})
        if interaction.get("resume_after") is not None:
            flush_text()
        pending_interaction.update(interaction)
        pending_steps.append(s.get("step_id"))
        if extra.get("time_basis") == "world":
            clock = _native_clock(
                s.get("timestamp"),
                extra.get("host_observed_at"),
                extra.get("native_source_id"),
            )
        else:
            # Older exports used the controller clock. Preserve it for recording
            # alignment, never reinterpret it as a World timestamp.
            recorded_at = (
                s.get("timestamp")
                if controller_timestamps
                else next(
                    (
                        receipt_times[call.get("tool_call_id")]
                        for call in calls
                        if receipt_times.get(call.get("tool_call_id"))
                    ),
                    None,
                )
            )
            clock = _native_clock(None, recorded_at, None)
        recorded_at = clock["recorded_at"]
        pending_clock = clock
        complete = any(
            isinstance(call, dict)
            and str(call.get("function_name") or call.get("name") or "").rsplit(
                "__", 1
            )[-1]
            == "mark_task_complete"
            for call in calls
        )
        obs, images = _atif_observation_parts(s, traj_path.parent)
        if reasoning:
            pending_analysis.append(reasoning)
        if msg:
            pending_plan.append(msg)
        if not calls and not obs and not images:
            if interaction.get("turn_end"):
                flush_text()
            continue
        ts_str = s.get("timestamp")
        ts_dt = _parse_iso(recorded_at)
        eps.append(
            {
                "idx": len(eps),
                "analysis": "\n\n".join(pending_analysis),
                "plan": "\n\n".join(pending_plan),
                "commands": [
                    {
                        "keystrokes": _fmt_tool_call(c),
                        "function_name": c.get("function_name"),
                        "background_requested": (c.get("arguments") or {}).get("run_in_background") is True
                        if isinstance(c.get("arguments"), dict) else False,
                        "answered": not extra.get("tool_result_is_error")
                        and any(
                            r.get("source_call_id") == c.get("tool_call_id")
                            and r.get("content")
                            for r in (s.get("observation") or {}).get("results", [])
                        ),
                    }
                    for c in calls
                ],
                "source_step_id": s.get("step_id"),
                "source_step_ids": list(pending_steps),
                "interaction": pending_interaction,
                "task_complete": complete,
                "raw_response": "",
                "terminal": obs,
                "images": images,
                "ts": ts_str,
                **clock,
                "at_unix": ts_dt.timestamp() if ts_dt else None,
                "tool_result_world_time": extra.get("tool_result_at")
                if extra.get("tool_result_time_basis") == "world"
                and _parse_iso(extra.get("tool_result_at"))
                else None,
                "tool_result_recorded_at": extra.get("tool_result_host_observed_at"),
                "tool": extra.get("tool_use_name"),
                "tool_error": bool(extra.get("tool_result_is_error")),
                "incoming_user_messages": pending_user_messages,
            }
        )
        pending_analysis, pending_plan, pending_user_messages = [], [], []
        pending_steps, pending_interaction = [], {}
    flush_text(complete=(traj.get("extra") or {}).get("run_complete") is True)
    if eps and (traj.get("extra") or {}).get("run_complete") is True:
        eps[-1]["task_complete"] = True
    return eps


@lru_cache(maxsize=1)
def _interaction_reader():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lifeworld_trajectory_interactions", Path(__file__).with_name("trajectory_interactions.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.project_interactions


def _image_from_source(source, source_root: Path | None, alt: str) -> dict | None:
    if not isinstance(source, dict):
        return None
    media_type = str(source.get("media_type") or "").lower()
    raw_path = source.get("path")
    if raw_path and source_root is not None:
        try:
            root = source_root.resolve()
            image_path = (root / str(raw_path)).resolve()
            image_path.relative_to(root)
        except (OSError, ValueError):
            return None
        if not image_path.is_file():
            return None
        if media_type not in _IMAGE_SUFFIXES:
            media_type = next(
                (
                    kind
                    for kind, suffix in _IMAGE_SUFFIXES.items()
                    if image_path.suffix.lower() == suffix
                ),
                "",
            )
        if media_type not in _IMAGE_SUFFIXES:
            return None
        return {
            "source_path": str(image_path),
            "media_type": media_type,
            "name": image_path.name,
            "alt": alt,
        }

    encoded = source.get("data")
    if media_type not in _IMAGE_SUFFIXES or not isinstance(encoded, str):
        return None
    compact = "".join(encoded.split())
    try:
        decoded = base64.b64decode(compact, validate=True)
    except Exception:
        return None
    if not decoded or len(decoded) > MAX_INLINE_IMAGE_BYTES:
        return None
    digest = hashlib.sha256(decoded).hexdigest()
    return {
        "inline_data": compact,
        "media_type": media_type,
        "name": digest + _IMAGE_SUFFIXES[media_type],
        "alt": alt,
    }


def _content_parts(content, source_root: Path | None, alt: str) -> tuple[str, list]:
    if isinstance(content, str):
        return content, []
    if isinstance(content, list):
        texts, images = [], []
        for part in content:
            text, found = _content_parts(part, source_root, alt)
            if text:
                texts.append(text)
            images.extend(found)
        return "\n".join(texts), images
    if not isinstance(content, dict):
        return (str(content), []) if content is not None else ("", [])

    kind = content.get("type")
    if kind == "text":
        return str(content.get("text") or ""), []
    if kind == "image":
        image = _image_from_source(content.get("source"), source_root, alt)
        return "", [image] if image else []
    if content.get("content") is not None:
        return _content_parts(content["content"], source_root, alt)
    return json.dumps(content, ensure_ascii=False, default=str), []


def _atif_raw_observation_text(step: dict, source_root: Path | None) -> str:
    extra = step.get("extra") or {}
    result_metadata = extra.get("tool_result_metadata") or {}
    raw_result = result_metadata.get("raw_tool_result") or {}
    if not isinstance(raw_result, dict) or raw_result.get("content") is None:
        return ""
    tool_name = extra.get("tool_use_name") or "tool result"
    text, _images = _content_parts(raw_result["content"], source_root, tool_name)
    return text.strip()


def _atif_observation_parts(
    step: dict, source_root: Path | None = None
) -> tuple[str, list]:
    results = ((step.get("observation") or {}).get("results")) or []
    tool_name = (step.get("extra") or {}).get("tool_use_name") or "tool result"
    texts, images = [], []
    for result in results:
        if not isinstance(result, dict) or result.get("content") is None:
            continue
        text, found = _content_parts(result["content"], source_root, tool_name)
        if text:
            texts.append(text)
        images.extend(found)
    raw_text = _atif_raw_observation_text(step, source_root)
    return _clip(raw_text or "\n".join(texts)), images


def _atif_observation(step: dict) -> str:
    return _atif_observation_parts(step)[0]


def _fmt_tool_call(call: dict) -> str:
    """One-line rendering of a tool call, Bash shown as the bare command."""
    if not isinstance(call, dict):
        return str(call)
    name = call.get("function_name") or "tool"
    args = call.get("arguments")
    if not isinstance(args, dict):
        return f"{name}: {args}" if args else name
    if name == "Bash":
        return (args.get("command") or "").strip() or name
    for k in ("file_path", "path", "pattern", "url", "query", "prompt", "command"):
        if args.get(k):
            return f"{name}: {args[k]}"
    return f"{name}: {json.dumps(args, ensure_ascii=False)[:400]}"


_THINK_RE = re.compile(r"</?think>", re.I)
# ATIF fills a tool step's message with this placeholder when the model emitted
# no prose of its own; it carries no information for a reader.
_EXEC_PLACEHOLDER_RE = re.compile(
    r"^\s*Executed \S+ (?:call|toolu)_[0-9a-zA-Z_]+\s*$", re.M
)


def _strip_think(msg: str) -> str:
    msg = _THINK_RE.sub("", msg or "")
    return _EXEC_PLACEHOLDER_RE.sub("", msg).strip()


# ---- claude-code live session transcript (running trials) ----


def _blocks_text(content) -> str:
    """Flatten an Anthropic content block list into plain text."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out = []
    for b in content:
        if isinstance(b, str):
            out.append(b)
        elif isinstance(b, dict):
            if b.get("text"):
                out.append(str(b["text"]))
            elif b.get("content") is not None:
                out.append(_blocks_text(b["content"]))
    return "\n".join(x for x in out if x)


def _latest_session_jsonl(agent_dir: Path):
    live = agent_dir / "claude-code.events.jsonl"
    if live.is_file():
        return live
    try:
        files = list((agent_dir / "sessions" / "projects").glob("**/*.jsonl"))
    except OSError:
        return None
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def _load_claude_session_episodes(agent_dir: Path) -> list:
    """Build episodes from a live Claude Code session transcript (.jsonl).

    Each `tool_use` block starts an episode; the matching `tool_result` (which
    arrives in a later user row) fills in its observation.
    """
    path = _latest_session_jsonl(agent_dir)
    if not path:
        return []
    eps, by_tool_id, pending = [], {}, []
    pending_clock = {}
    for row, timing in _claude_rows(path):
        if row.get("isSidechain"):
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if row.get("type") == "assistant":
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") in ("text", "thinking"):
                    txt = _strip_think(b.get("text") or b.get("thinking") or "")
                    if txt:
                        pending.append(txt)
                        pending_clock = timing
                elif b.get("type") == "tool_use":
                    _ts = row.get("timestamp")
                    _ts_dt = _parse_iso(timing.get("recorded_at"))
                    ep = {
                        "idx": len(eps),
                        "analysis": "\n\n".join(pending),
                        "plan": "",
                        "commands": [
                            _fmt_tool_call(
                                {
                                    "function_name": b.get("name"),
                                    "arguments": b.get("input"),
                                }
                            )
                        ],
                        "task_complete": False,
                        "raw_response": "",
                        "terminal": "",
                        "images": [],
                        "ts": _ts,
                        **timing,
                        "at_unix": _ts_dt.timestamp() if _ts_dt else None,
                        "tool": b.get("name"),
                        "tool_error": False,
                    }
                    ep["commands"] = [{"keystrokes": ep["commands"][0]}]
                    eps.append(ep)
                    if b.get("id"):
                        by_tool_id[b["id"]] = ep
                    pending = []
        elif row.get("type") == "user":
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    ep = by_tool_id.get(b.get("tool_use_id"))
                    if ep is not None:
                        terminal, images = _content_parts(
                            b.get("content"), agent_dir, ep.get("tool") or "tool result"
                        )
                        ep["terminal"] = _clip(terminal)
                        ep["images"] = images
                        ep["tool_error"] = bool(b.get("is_error"))
                        ep["tool_result_world_time"] = timing.get("world_time")
                        ep["tool_result_recorded_at"] = timing.get("recorded_at")
    if pending:
        eps.append(
            {
                "idx": len(eps),
                "analysis": "\n\n".join(pending),
                "plan": "",
                "commands": [],
                "task_complete": False,
                "raw_response": "",
                "terminal": "",
                "images": [],
                "ts": pending_clock.get("world_time"),
                **pending_clock,
                "at_unix": _parse_iso(pending_clock.get("recorded_at")).timestamp()
                if _parse_iso(pending_clock.get("recorded_at"))
                else None,
                "tool": None,
                "tool_error": False,
            }
        )
    return eps


def _native_clock(world_time, host_observed_at, source_id):
    trusted = (
        _parse_iso(world_time) is not None
        and isinstance(source_id, str)
        and bool(source_id.strip())
    )
    return {
        "recorded_at": host_observed_at if _parse_iso(host_observed_at) else None,
        "world_time": world_time if trusted else None,
        "world_time_source": "native_output" if trusted else None,
        "native_source_id": source_id if trusted else None,
    }


def _claude_rows(path: Path):
    times = {}
    timing = path.with_name(path.stem + ".timing.jsonl")
    if timing.is_file():
        with timing.open("rb") as source:
            for line in source:
                if not line.endswith(b"\n"):
                    break
                row = json.loads(line)
                if set(row) == {"line", "world_time", "host_observed_at", "source_id"}:
                    times[row["line"]] = _native_clock(
                        row["world_time"], row["host_observed_at"], row["source_id"]
                    )
                elif set(row) == {"line", "observed_at"}:
                    # A historical receipt is useful for video, not World time.
                    times[row["line"]] = _native_clock(None, row["observed_at"], None)
    with path.open("rb") as source:
        for number, line in enumerate(source, 1):
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(row, dict):
                yield row, times.get(number, _native_clock(None, None, None))


def _parse_iso(s):
    try:
        parsed = datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _clip(text: str, max_chars: int = MAX_TERMINAL_CHARS) -> str:
    if text and len(text) > max_chars:
        return (
            text[:max_chars]
            + f"\n…(共 {len(text)} 字符，此处截断 {len(text) - max_chars})"
        )
    return text or ""


# =============================================================================
# Scanning (incremental, exclusion-aware)
# =============================================================================


def _stat_pair(p):
    try:
        st = os.stat(p)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


_AGENT_STATE_MEMO = {}


def _agent_dir_state(agent_dir):
    """(child count, newest child mtime_ns) for a trial's agent/ directory.

    This walk costs ~900ms per trial on CPFS, so it is only ever done for
    trials that are still capable of changing, and memoised within one scan
    pass (the signature and the idle check both need it).
    """
    key = str(agent_dir)
    if key in _AGENT_STATE_MEMO:
        return _AGENT_STATE_MEMO[key]
    n, newest = 0, 0
    try:
        with os.scandir(agent_dir) as it:
            for ent in it:
                if ent.is_dir(follow_symlinks=False):
                    n += 1
                    try:
                        newest = max(newest, ent.stat().st_mtime_ns)
                    except OSError:
                        pass
    except OSError:
        pass
    _AGENT_STATE_MEMO[key] = (n, newest)
    return n, newest


def _trial_sig(d: Path):
    """Cheap fingerprint of a trial dir — changes whenever its content does.

    Lets watch mode skip re-reading every episode file of finished trials.
    """
    # Completed trials only need their terminal contracts checked. Walking
    # agent/ for these dominated scan time (~900ms each) for no benefit.
    done = _stat_pair(d / "result.json")
    if done != (0, 0):
        return (
            "done",
            done,
            _stat_pair(d / "score-breakdown.json"),
            _stat_pair(d / "model-usage.json"),
            _stat_pair(d / "verifier" / "world_state.json"),
            _stat_pair(d / "verifier" / "world_snapshot_capture.json"),
            _stat_pair(d / "native-bootstrap.json"),
            _stat_pair(d / "native-runtime-terminal" / "native-status.json"),
            _stat_pair(d / "agent" / "agent-termination.json"),
            _stat_pair(d / "agent" / "world-idle.jsonl"),
            _stat_pair(d / "verifier" / "world_snapshot.json"),
        )
    sig = [
        _stat_pair(p)
        for p in (
            d / "config.json",
            d / "native-bootstrap.json",
            d / "model-usage.json",
            d / "verifier" / "reward.json",
            d / "score-breakdown.json",
            d / "verifier" / "scorecard.json",
            d / "verifier" / "world_state.json",
            d / "verifier" / "world_snapshot_capture.json",
            d / "agent" / "trajectory.json",
            d / "agent" / "agent-termination.json",
            d / "agent" / "world-idle.jsonl",
            d / "verifier" / "world_snapshot.json",
            d / "agent" / "native-user-delivery.jsonl",
            d / "agent" / "user-simulator.jsonl",
            d / "agent" / "user-turns.jsonl",
            d / "agent" / "claude-code.events.jsonl",
            d / "agent" / "claude-code.events.timing.jsonl",
            d / "agent" / "claude-code.txt",
            d / "media" / "desktop" / "recording.json",
            d / "media" / "desktop" / "live.json",
            d / "media" / "desktop" / "live.png",
            d / "media" / "desktop" / "recording.mp4",
        )
    ]
    sig.append(_agent_dir_state(d / "agent"))
    return ("live", tuple(sig))


def scan_jobs(root: Path, base: Path = None, excluded=frozenset(), cache=None) -> dict:
    """Recursively build {subdir: {...}, "_trials": [...], "_rel": "rel/path"}.

    `excluded` holds root-relative dir paths that are skipped entirely (they are
    neither scanned nor rendered). `cache` maps trial path → (sig, info) so that
    unchanged trials are not re-parsed on every watch tick.
    """
    if base is None:
        _AGENT_STATE_MEMO.clear()  # memo is valid for one pass only
    root = Path(root)
    base = Path(base) if base is not None else root
    rel_self = _relpath(base, root)
    node = {"_trials": [], "_rel": rel_self}
    try:
        children = sorted(root.iterdir())
    except OSError:
        return node
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        rel = _relpath(base, child)
        if rel in excluded:
            continue
        if _is_trial_dir(child):
            info = _parse_trial_cached(child, cache)
            info = dict(info, rel=rel)
            node["_trials"].append(info)
        else:
            sub = scan_jobs(child, base, excluded, cache)
            if _count(sub) > 0:
                node[child.name] = sub
    return node


def _parse_trial_cached(child: Path, cache):
    if cache is None:
        return parse_trial(child)
    key = str(child)
    sig = _trial_sig(child)
    hit = cache.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    info = parse_trial(child)
    cache[key] = (sig, info)
    return info


def _relpath(base: Path, p: Path) -> str:
    try:
        rel = os.path.relpath(str(p), str(base))
    except ValueError:
        return str(p)
    return "" if rel == "." else rel.replace(os.sep, "/")


def _subnodes(node):
    return [
        (k, v) for k, v in node.items() if not k.startswith("_") and isinstance(v, dict)
    ]


def _count(node):
    c = len(node.get("_trials", []))
    for _, v in _subnodes(node):
        c += _count(v)
    return c


def _flatten(node):
    items = list(node.get("_trials", []))
    for _, v in _subnodes(node):
        items.extend(_flatten(v))
    return items


def trial_slug(t: dict) -> str:
    return t.get("viewer_id") or t["name"].replace("/", "_").replace(" ", "_")


def _asset_name(image: dict) -> str:
    raw = Path(str(image.get("name") or "image")).name
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    suffix = _IMAGE_SUFFIXES.get(image.get("media_type"), "")
    if not safe:
        safe = hashlib.sha256(str(image.get("source_path") or raw).encode()).hexdigest()
    if suffix and not safe.lower().endswith(suffix):
        safe += suffix
    return safe


def _detail_payload(trial: dict) -> dict:
    slug = trial_slug(trial)
    payload = dict(trial)
    episodes = []
    for episode in trial.get("episodes") or []:
        public_episode = dict(episode)
        images = []
        for image in episode.get("images") or []:
            public_image = {
                key: value
                for key, value in image.items()
                if key not in {"source_path", "inline_data"}
            }
            if image.get("source_path") or image.get("inline_data"):
                public_image["src"] = f"lwassets/{slug}/{_asset_name(image)}"
            if public_image.get("src"):
                images.append(public_image)
        public_episode["images"] = images
        episodes.append(public_episode)
    payload["episodes"] = episodes
    recording = trial.get("recording")
    if isinstance(recording, dict):
        public_recording = {
            key: value
            for key, value in recording.items()
            if key not in {"source_video", "source_poster", "source_live_preview"}
        }
        if recording.get("source_video"):
            public_recording["src"] = (
                f"lwassets/{slug}/{recording.get('video_name', 'recording.mp4')}"
            )
        if recording.get("source_poster"):
            public_recording["poster_src"] = (
                f"lwassets/{slug}/{recording.get('poster_name', 'poster.png')}"
            )
        payload["recording"] = public_recording
    return payload


def _copy_file_asset(source: Path, target: Path) -> bool:
    try:
        source_stat = source.stat()
    except OSError:
        return False
    try:
        target_stat = target.stat()
    except OSError:
        target_stat = None
    if (
        target_stat
        and target_stat.st_size == source_stat.st_size
        and target_stat.st_mtime_ns == source_stat.st_mtime_ns
    ):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(source, temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    try:
        target.chmod(0o644)
    except OSError:
        pass
    return True


def _copy_trial_assets(trial: dict, output_dir: Path) -> int:
    asset_dir = output_dir / "lwassets" / trial_slug(trial)
    copied = 0
    for episode in trial.get("episodes") or []:
        for image in episode.get("images") or []:
            source_value = image.get("source_path")
            inline_data = image.get("inline_data")
            if not source_value and not inline_data:
                continue
            target = asset_dir / _asset_name(image)
            if source_value:
                if not _copy_file_asset(Path(source_value), target):
                    continue
            else:
                try:
                    payload = base64.b64decode(inline_data, validate=True)
                except Exception:
                    continue
                try:
                    if target.stat().st_size == len(payload):
                        continue
                except OSError:
                    pass
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
            try:
                target.chmod(0o644)
            except OSError:
                pass
            copied += 1

    recording = trial.get("recording")
    if isinstance(recording, dict):
        for source_key, name_key in (
            ("source_video", "video_name"),
            ("source_poster", "poster_name"),
        ):
            source_value = recording.get(source_key)
            name = Path(str(recording.get(name_key) or "")).name
            if source_value and name:
                copied += int(_copy_file_asset(Path(source_value), asset_dir / name))
    return copied


# =============================================================================
# Monitor state (exclusion list) + control plane
# =============================================================================


def norm_rel(root: Path, p) -> str:
    """Normalize a user/browser-supplied path into a root-relative posix path."""
    if not isinstance(p, str):
        return ""
    p = p.strip()
    if not p:
        return ""
    if os.path.isabs(p):
        try:
            p = os.path.relpath(os.path.realpath(p), str(root))
        except ValueError:
            return ""
    p = p.replace(os.sep, "/").strip("/")
    if p in ("", ".") or p.startswith("../"):
        return ""
    return p


class Monitor:
    """Shared state between the watch loop and the HTTP control API."""

    def __init__(self, root: Path, state_path: Path, interval: int):
        self.root = Path(root)
        self.state_path = Path(state_path)
        self.interval = interval
        self.lock = threading.Lock()
        self.rescan = threading.Event()
        self.excluded = set()
        self.generation = 0
        self.updated_at = None
        self.n_trials = 0
        self.live_frames: dict[str, Path] = {}
        self.scanning = False
        self._state_mtime = None
        self.reload_state()

    # ---- persistence -------------------------------------------------
    def reload_state(self):
        """Re-read the state file if it changed on disk (honours manual edits)."""
        try:
            mtime = self.state_path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime == self._state_mtime:
            return
        self._state_mtime = mtime
        data = read_json(self.state_path) or {}
        raw = data.get("excluded") or []
        with self.lock:
            self.excluded = {r for r in (norm_rel(self.root, x) for x in raw) if r}

    def save_state(self):
        with self.lock:
            payload = {
                "root": str(self.root),
                "excluded": sorted(self.excluded),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._state_mtime = self.state_path.stat().st_mtime_ns
        except OSError as ex:
            print(
                f"  ! could not write state file {self.state_path}: {ex}",
                file=sys.stderr,
            )

    # ---- mutations ---------------------------------------------------
    def exclude(self, path) -> bool:
        rel = norm_rel(self.root, path)
        if not rel:
            return False
        with self.lock:
            if rel in self.excluded:
                return False
            self.excluded.add(rel)
        self.save_state()
        self.rescan.set()
        print(f"  – excluded from monitoring: {rel}")
        return True

    def restore(self, path) -> bool:
        rel = norm_rel(self.root, path)
        with self.lock:
            if rel not in self.excluded:
                return False
            self.excluded.discard(rel)
        self.save_state()
        self.rescan.set()
        print(f"  + restored to monitoring: {rel}")
        return True

    # ---- snapshots ---------------------------------------------------
    def snapshot(self) -> set:
        with self.lock:
            return set(self.excluded)

    def set_live_trials(self, trials: list[dict]) -> None:
        root = self.root.resolve()
        frames: dict[str, Path] = {}
        for trial in trials:
            recording = trial.get("recording")
            if not isinstance(recording, dict):
                continue
            source = recording.get("source_live_preview")
            if not source:
                continue
            try:
                frame = Path(source).resolve()
                frame.relative_to(root)
            except (OSError, ValueError):
                continue
            frames[trial_slug(trial)] = frame
        with self.lock:
            self.live_frames = frames

    def live_frame(self, slug: str) -> Path | None:
        with self.lock:
            frame = self.live_frames.get(slug)
        return frame if frame is not None and frame.is_file() else None

    def page_cfg(self, watch: bool) -> dict:
        with self.lock:
            return {
                "app": "lifeviz",
                "root": str(self.root),
                "state_path": str(self.state_path),
                "excluded": sorted(self.excluded),
                "generation": self.generation,
                "updated_at": self.updated_at,
                "interval_s": self.interval,
                "watch": watch,
                "n_trials": self.n_trials,
            }

    def bump(self, n_trials: int):
        with self.lock:
            self.generation += 1
            self.n_trials = n_trials
            self.updated_at = datetime.now().isoformat(timespec="seconds")


# =============================================================================
# HTTP control server (local only; static deploys degrade gracefully)
# =============================================================================


def start_server(
    out_dir: Path, monitor: Monitor, port: int, bind: str, live_media: bool
):
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(out_dir), **kw)

        def log_message(self, *a):  # keep the watch loop's output readable
            pass

        def end_headers(self):
            # Pages are regenerated continuously — never let a proxy cache them.
            self.send_header("Cache-Control", "no-store, must-revalidate")
            super().end_headers()

        def _send_json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_live_frame(self, slug: str):
            frame = monitor.live_frame(slug) if live_media else None
            if frame is None:
                return self._send_json({"error": "live frame not found"}, 404)
            try:
                body = frame.read_bytes()
            except OSError:
                return self._send_json({"error": "live frame unavailable"}, 404)
            if not body or len(body) > MAX_INLINE_IMAGE_BYTES:
                return self._send_json({"error": "invalid live frame"}, 422)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _route(self):
            return self.path.split("?")[0].rstrip("/") or "/"

        def do_GET(self):
            route = self._route()
            if route == "/api/state":
                return self._send_json(monitor.page_cfg(watch=True))
            if route == "/api/live-frame" and live_media:
                query = parse_qs(urlsplit(self.path).query)
                slug = (query.get("trial") or [""])[0]
                return self._send_live_frame(slug)
            return super().do_GET()

        def do_POST(self):
            route = self._route()
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
            if route == "/api/exclude":
                ok = monitor.exclude(body.get("path"))
            elif route == "/api/restore":
                ok = monitor.restore(body.get("path"))
            elif route == "/api/rescan":
                monitor.rescan.set()
                ok = True
            else:
                return self._send_json({"error": "not found"}, 404)
            payload = monitor.page_cfg(watch=True)
            payload["ok"] = ok
            return self._send_json(payload)

    httpd = ThreadingHTTPServer((bind, port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


# =============================================================================
# HTML generation
# =============================================================================

_HEAVY_TRIAL_FIELDS = (
    "episodes",
    "progress",
    "instruction",
    "world_state",
    "recording",
    "scorecard",
    "task_explanation",
    "runtime_evidence",
)


def _json_for_inline_script(value) -> str:
    """Serialize data without allowing it to terminate the surrounding script."""
    return (
        json.dumps(value, ensure_ascii=False, default=str)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _summarize_tree(node: dict) -> dict:
    """Strip per-episode payloads — the browser page shows only summary chips."""
    out = {
        "_rel": node.get("_rel", ""),
        "_trials": [
            {k: v for k, v in t.items() if k not in _HEAVY_TRIAL_FIELDS}
            for t in node.get("_trials", [])
        ],
    }
    for name, sub in _subnodes(node):
        out[name] = _summarize_tree(sub)
    return out


def _page_theme(template: str, cfg: dict) -> str:
    """A platform wrapper owns theme controls; standalone pages own their own."""
    standalone = not cfg.get("platform_theme", False)
    return template.replace(
        "__THEME_HEAD__", "<script>" + _THEME_JS + "</script>" if standalone else ""
    ).replace("__THEME_BUTTON__", _THEME_BUTTON if standalone else "")


def generate_browser(tree: dict, root_name: str, cfg: dict) -> str:
    return (
        _page_theme(BROWSER_TEMPLATE, cfg)
        .replace(
            "__TREE_JSON__",
            _json_for_inline_script(_summarize_tree(tree)),
        )
        .replace("__CFG_JSON__", _json_for_inline_script(cfg))
        .replace("__ROOT_NAME__", html_mod.escape(root_name))
    )


def generate_detail(trial: dict, cfg: dict) -> str:
    if cfg.get("snapshot_url"):
        cfg = {**cfg, "watch": True}
    payload = _detail_payload(trial)
    recording = payload.get("recording")
    source_recording = trial.get("recording")
    if (
        cfg.get("live_media")
        and isinstance(recording, dict)
        and isinstance(source_recording, dict)
        and source_recording.get("source_live_preview")
    ):
        recording["live_src"] = f"api/live-frame?trial={quote(trial_slug(trial))}"
    return (
        _page_theme(DETAIL_TEMPLATE, cfg)
        .replace(
            "__DISPLAY_JS__",
            Path(__file__).with_name("trajectory_display.js").read_text(),
        )
        .replace("__TRIAL_JSON__", _json_for_inline_script(payload))
        .replace("__CFG_JSON__", _json_for_inline_script(cfg))
    )


# ---- shared CSS (light/dark themable) ----

_CSS = r"""
:root{--bg:#f8f9fb;--bg2:#ffffff;--bg3:#f0f2f5;--border:#e2e5ea;--fg:#2d3748;--fg2:#4a5568;--fg3:#a0aec0;--blue:#3b82f6;--green:#22c55e;--teal:#14b8a6;--amber:#f59e0b;--orange:#f97316;--red:#ef4444;--purple:#8b5cf6;--pink:#ec4899;--cyan:#06b6d4;--indigo:#6366f1;--sidebar-bg:#f5f7fa;--topnav-bg:linear-gradient(135deg,#f0f4ff,#f5f3ff,#f0fdf4);--topnav-shadow:0 1px 4px rgba(0,0,0,.06);--accent-op:.5;--row-border:rgba(226,229,234,.6);--term-bg:#f4f7fb;--term-fg:#293c55;--code-kw:#cf222e;--code-str:#0a3069}
[data-theme="dark"]{--bg:#0f1118;--bg2:#171b26;--bg3:#1e2330;--border:#2a3040;--fg:#d0d7e3;--fg2:#a0aab8;--fg3:#5c6478;--blue:#60a5fa;--green:#4ade80;--teal:#2dd4bf;--amber:#fbbf24;--orange:#fb923c;--red:#f87171;--purple:#a78bfa;--pink:#f472b6;--cyan:#22d3ee;--indigo:#818cf8;--sidebar-bg:#161a24;--topnav-bg:linear-gradient(135deg,#1a1f30,#1c2235,#1a2030);--topnav-shadow:0 2px 12px rgba(0,0,0,.3);--accent-op:1;--row-border:rgba(42,48,64,.5);--term-bg:#0b0e16;--term-fg:#c8d0dc;--code-kw:#ff7b72;--code-str:#a5d6ff}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:'Inter',-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;background:var(--bg);color:var(--fg);line-height:1.65;font-size:14px;-webkit-font-smoothing:antialiased}
.topnav{background:var(--topnav-bg);border-bottom:1px solid var(--border);box-shadow:var(--topnav-shadow);padding:12px 24px;display:flex;align-items:center;gap:12px;position:sticky;top:0;z-index:100}
.topnav::after{content:'';position:absolute;bottom:0;left:0;right:0;height:2px;background:linear-gradient(90deg,var(--blue),var(--purple),var(--pink),var(--teal));opacity:var(--accent-op)}
.topnav .title{font-size:15px;font-weight:700;letter-spacing:1px;background:linear-gradient(135deg,var(--blue),var(--purple));-webkit-background-clip:text;-webkit-text-fill-color:transparent;white-space:nowrap}
.topnav .subtitle{font-size:14px;color:var(--fg2);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{display:inline-flex;align-items:center;gap:4px;padding:3px 10px;border-radius:12px;font-size:11px;font-weight:600}
.badge-green{background:rgba(34,197,94,.12);color:var(--green);border:1px solid rgba(34,197,94,.25)}
.badge-red{background:rgba(239,68,68,.12);color:var(--red);border:1px solid rgba(239,68,68,.25)}
.badge-amber{background:rgba(245,158,11,.12);color:var(--amber);border:1px solid rgba(245,158,11,.25)}
.badge-gray{background:var(--bg3);color:var(--fg2);border:1px solid var(--border)}
.theme-toggle{background:var(--bg3);border:1px solid var(--border);border-radius:6px;padding:4px 10px;cursor:pointer;font-size:14px;transition:all .15s;color:var(--fg2);white-space:nowrap}
.theme-toggle:hover{border-color:var(--blue)}
.theme-toggle.on{border-color:var(--green);color:var(--green)}
.livedot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--green);margin-right:5px;animation:pulse 1.6s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}
.stamp{font-size:11px;color:var(--fg3);font-variant-numeric:tabular-nums;white-space:nowrap}
"""

_THEME_BUTTON = '<button class="theme-toggle" type="button" data-lifeviz-theme onclick="toggleTheme()" aria-label="切换到深色主题" aria-pressed="false">深色</button>'

_THEME_JS = r"""
function applyTheme(value){
  const theme=value==='dark'?'dark':'light';
  document.documentElement.setAttribute('data-theme',theme);
  document.documentElement.style.colorScheme=theme;
  if(window.LifeWorldNativeReviewTheme)window.LifeWorldNativeReviewTheme(theme);
  document.querySelectorAll('[data-lifeviz-theme]').forEach(button=>{
    button.textContent=theme==='dark'?'浅色':'深色';
    button.setAttribute('aria-pressed',String(theme==='dark'));
    button.setAttribute('aria-label','切换到'+button.textContent+'主题');
  });
}
function toggleTheme(){
  const theme=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';
  applyTheme(theme);
  try{localStorage.setItem('lw-theme',theme)}catch(error){}
}
(function(){
  let saved='light';
  try{saved=localStorage.getItem('lw-theme')}catch(error){}
  applyTheme(saved);
  document.addEventListener('DOMContentLoaded',()=>applyTheme(document.documentElement.getAttribute('data-theme')));
  window.addEventListener('storage',event=>{
    if(event.key==='lw-theme'||event.key===null)applyTheme(event.newValue);
  });
})();
"""

_TIME_JS = r"""
// Use a fixed display timezone, independent of both browser and source timezone.
function fmtWorldTime(s){
  let raw=String(s||'');
  if(!/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(raw))return '';
  // Legacy task dates without an offset describe local story time.
  if(!/(Z|[+-]\d{2}:\d{2})$/i.test(raw))raw+='+08:00';
  const date=new Date(raw.replace(' ','T'));
  if(!Number.isFinite(date.getTime()))return '';
  const parts=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',year:'2-digit',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(date);
  const p=Object.fromEntries(parts.map(part=>[part.type,part.value]));
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second} UTC+8`;
}
"""

# Shared live-refresh plumbing. `api` is null on static hosts, in which case the
# page falls back to a plain timed reload.
_LIVE_JS = r"""
let API=null;               // server state payload, or null on a static host
async function probeApi(){
  if(CFG.standalone_api===false)return null;
  try{
    const r=await fetch('api/state',{cache:'no-store'});
    if(!r.ok)return null;
    const j=await r.json();
    return (j&&j.app==='lifeviz')?j:null;
  }catch(e){return null}
}
async function postApi(route,body){
  const base=CFG.platform_api?CFG.platform_api+'/':'api/';
  const r=await fetch(base+route,{method:'POST',cache:'no-store',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
  if(!r.ok)throw new Error('HTTP '+r.status);
  return r.json();
}
let autoPreference=true;
function autoOn(){try{return localStorage.getItem('lw-auto')!=='0'}catch(error){return autoPreference}}
function setAuto(v){autoPreference=Boolean(v);try{localStorage.setItem('lw-auto',v?'1':'0')}catch(error){}}
let _liveTimer=null;
let liveGen=null;        // generation the reload poller compares against
let pauseReload=false;   // set once local edits exist, so a reload can't clobber them
function reloadFresh(){
  const url=new URL(location.href);
  url.searchParams.set('_lw_refresh',String(Date.now()));
  location.replace(url.href);
}
function startLive(baseGen,intervalS){
  stopLive();
  if(!CFG.watch)return;
  liveGen=baseGen;
  if(!autoOn())return;
  if(API){
    // Poll the generation counter; the watch loop bumps it after each rescan.
    _liveTimer=setInterval(async()=>{
      const s=await probeApi();
      if(!s||s.generation===liveGen)return;
      if(pauseReload){liveGen=s.generation;if(window.onLiveTick)window.onLiveTick(s);return}
      reloadFresh();
    },5000);
  }else if(window.onStaticLiveTick){
    _liveTimer=setInterval(()=>window.onStaticLiveTick(),Math.max(intervalS||60,5)*1000);
  }else{
    _liveTimer=setTimeout(()=>{if(!pauseReload)reloadFresh()},Math.max(intervalS||60,5)*1000);
  }
}
function stopLive(){if(_liveTimer){clearInterval(_liveTimer);clearTimeout(_liveTimer);_liveTimer=null}}
function fmtStamp(s){if(!s)return '';return String(s).replace('T',' ').slice(5)}
function durationSeconds(item){
  const raw=item&&item.duration_s;
  let value=(typeof raw==='number'&&Number.isFinite(raw))?raw:null;
  if(item&&item.status==='running'&&item.duration_live_since){
    const started=Date.parse(item.duration_live_since);
    if(Number.isFinite(started)){
      const wall=Math.max(0,(Date.now()-started)/1000);
      value=value===null?wall:Math.max(value,wall);
    }
  }
  return value;
}
function durationLabel(item){
  const seconds=durationSeconds(item);
  return seconds===null?'':((item&&item.duration_estimated)?'~':'')+fmtSimulated(seconds);
}
function fmtSimulated(sec){
  if(sec==null||!Number.isFinite(sec)||sec<0)return '—';
  sec=Math.floor(sec);
  const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60),s=sec%60;
  return `${d?d+'d ':''}${d||h?h+'h ':''}${d||h||m?m+'m ':''}${s}s`;
}
function copyText(txt,btn){
  const done=()=>{const o=btn.textContent;btn.textContent='✓ 已复制';setTimeout(()=>btn.textContent=o,1500)};
  if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(txt).then(done,()=>fallback())}
  else fallback();
  function fallback(){
    const ta=document.createElement('textarea');ta.value=txt;ta.style.position='fixed';ta.style.opacity='0';
    document.body.appendChild(ta);ta.select();try{document.execCommand('copy');done()}catch(e){prompt('手动复制：',txt)}
    document.body.removeChild(ta);
  }
}
"""


# ---- browser page ----

BROWSER_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">__THEME_HEAD__<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<title>LifeWorld Runs — __ROOT_NAME__</title>
<style>__CSS__
.content{max-width:1200px;margin:0 auto;padding:24px}
.stats-bar{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:18px 24px;margin-bottom:16px;display:flex;flex-wrap:wrap;gap:32px}
.stat{text-align:center}.stat .val{font-size:26px;font-weight:700;font-variant-numeric:tabular-nums}.stat .lbl{font-size:10px;color:var(--fg3);text-transform:uppercase;letter-spacing:.6px;margin-top:2px}
.stat.s-total .val{color:var(--blue)}.stat.s-pass .val{color:var(--green)}.stat.s-fail .val{color:var(--red)}.stat.s-avg .val{color:var(--purple)}.stat.s-run .val{color:var(--amber)}.stat.s-dead .val{color:var(--fg3)}
.folder{margin-bottom:6px}
.folder-h{display:flex;align-items:center;gap:8px;padding:9px 12px;cursor:pointer;border-radius:8px;user-select:none;transition:background .1s}
.folder-h:hover{background:var(--bg3)}
.folder-h .chev{color:var(--fg3);font-size:11px;transition:transform .15s;width:12px}
.folder-h.open .chev{transform:rotate(90deg)}
.folder-h .fname{font-size:14px;font-weight:600;color:var(--blue)}
.folder-h .fcnt{font-size:11px;color:var(--fg3);flex:1}
.folder-c{margin-left:20px;border-left:1px solid var(--border);padding-left:10px;display:none}
.folder-c.open{display:block}
.del{opacity:0;background:none;border:1px solid transparent;border-radius:5px;color:var(--fg3);cursor:pointer;font-size:12px;line-height:1;padding:3px 7px;transition:all .12s;flex-shrink:0}
.folder-h:hover .del,.card:hover .del{opacity:.65}
.del:hover{opacity:1!important;color:var(--red);border-color:rgba(239,68,68,.4);background:rgba(239,68,68,.08)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:12px;margin:10px 0 14px}
.card{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:16px 18px;cursor:pointer;transition:all .15s;border-left:3px solid var(--fg3);position:relative}
.card:hover{border-color:rgba(59,130,246,.4);box-shadow:0 4px 16px rgba(0,0,0,.06);transform:translateY(-1px)}
.card.ok{border-left-color:var(--green)}.card.bad{border-left-color:var(--red)}.card.run{border-left-color:var(--amber)}
.card.cancel{border-left-color:var(--fg3)}.card.stale{border-left-color:var(--orange)}.card.unk{border-left-color:var(--fg3)}
.card.cancel,.card.stale{opacity:.72}.card.cancel:hover,.card.stale:hover{opacity:1}
.card .del{position:absolute;top:8px;right:8px}
.card .ct{font-size:14px;font-weight:700;margin-bottom:2px;padding-right:26px}
.card .cmodel{font-size:11px;color:var(--fg3);margin-bottom:10px;font-family:monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card .crow{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-size:11px;padding:2px 9px;border-radius:6px;background:var(--bg3);color:var(--fg2);border:1px solid var(--border);font-variant-numeric:tabular-nums}
.chip.reward-ok{background:rgba(34,197,94,.1);color:var(--green);border-color:rgba(34,197,94,.25);font-weight:700}
.chip.reward-bad{background:rgba(239,68,68,.1);color:var(--red);border-color:rgba(239,68,68,.25);font-weight:700}
.chip.st-run{background:rgba(245,158,11,.12);color:var(--amber);border-color:rgba(245,158,11,.3);font-weight:600}
.chip.st-cancel{background:rgba(160,174,192,.14);color:var(--fg3);border-color:var(--border);font-weight:600}
.chip.st-stale{background:rgba(249,115,22,.12);color:var(--orange);border-color:rgba(249,115,22,.3);font-weight:600}
.chip.st-ok{background:rgba(34,197,94,.1);color:var(--green);border-color:rgba(34,197,94,.25);font-weight:600}
.chip.st-bad{background:rgba(239,68,68,.1);color:var(--red);border-color:rgba(239,68,68,.25);font-weight:600}
.excl{background:var(--bg2);border:1px solid var(--border);border-left:3px solid var(--orange);border-radius:10px;padding:10px 18px;margin-bottom:18px}
.excl h4{font-size:11px;text-transform:uppercase;letter-spacing:.7px;color:var(--orange);display:flex;align-items:center;gap:8px;cursor:pointer;user-select:none}
.excl h4 .sp{flex:1}
.excl h4 .chev{font-size:9px;transition:transform .15s;opacity:.7}
.excl.open h4 .chev{transform:rotate(90deg)}
.excl h4 .n{background:rgba(249,115,22,.14);border:1px solid rgba(249,115,22,.3);border-radius:9px;padding:0 7px;font-variant-numeric:tabular-nums}
.excl-b{display:none;margin-top:8px}
.excl.open .excl-b{display:block}
.excl .row{display:flex;align-items:center;gap:10px;padding:4px 0;border-bottom:1px solid var(--row-border);font-size:12.5px;font-family:'SFMono-Regular',Consolas,Menlo,monospace;color:var(--fg2)}
.excl .row:last-child{border-bottom:none}
.excl .row span{flex:1;overflow:hidden;text-overflow:ellipsis}
.excl .row button{background:var(--bg3);border:1px solid var(--border);border-radius:5px;color:var(--fg2);cursor:pointer;font-size:11px;padding:2px 9px}
.excl .row button:hover{border-color:var(--green);color:var(--green)}
.excl .note{font-size:11.5px;color:var(--fg3);margin-top:8px;line-height:1.6;font-family:'SFMono-Regular',Consolas,Menlo,monospace;word-break:break-all}
.mini{background:var(--bg3);border:1px solid var(--border);border-radius:6px;color:var(--fg2);cursor:pointer;font-size:11px;padding:3px 10px;font-family:inherit}
.mini:hover{border-color:var(--blue);color:var(--blue)}
</style></head><body>
<div class="topnav"><span class="title">LIFEWORLD RUNS</span><span class="subtitle">__ROOT_NAME__</span>
<span class="stamp" id="stamp"></span>
<button class="theme-toggle" id="autobtn" onclick="toggleAuto()" title="自动刷新">⟳</button>
__THEME_BUTTON__</div>
<div class="content" id="content"></div>
<script>
let TREE=__TREE_JSON__;
const CFG=__CFG_JSON__;
function e(s){const d=document.createElement('div');d.textContent=(s===null||s===undefined)?'':(''+s);return d.innerHTML}
// e() leaves quotes intact; paths go into quoted onclick attrs, so escape those too.
function a(s){return e(s).replace(/"/g,'&quot;').replace(/'/g,'&#39;')}
function slug(t){return t.viewer_id||(t.name||'').replace(/\//g,'_').replace(/ /g,'_')}
function fmtInt(x){return (x||0).toLocaleString()}
__TIME_JS__
__LIVE_JS__

// Client-side hidden set. On a static host this IS the exclusion list (it can
// be copied into the state file); with the API it is only an optimistic echo
// that disappears on the next reload, since the server tree already omits it.
const HKEY='lw-hidden:'+(CFG.root||'');
let hidden=new Set();          // excluded during this page's lifetime
let serverExcluded=new Set();  // already excluded when the page was generated
let exclOpen=false;            // the "已忽略" panel starts collapsed
let needsReload=false;         // a restore that this page's tree cannot show
function loadHidden(){try{hidden=new Set(JSON.parse(localStorage.getItem(HKEY)||'[]'))}catch(err){hidden=new Set()}}
function saveHidden(){try{localStorage.setItem(HKEY,JSON.stringify([...hidden]))}catch(err){}}
function exclList(){const s=new Set(serverExcluded);hidden.forEach(p=>s.add(p));return [...s].sort()}
function treeHas(rel,n){
  n=n||TREE;
  if(n._rel===rel)return true;
  if((n._trials||[]).some(t=>t.rel===rel))return true;
  return Object.keys(n).some(k=>!k.startsWith('_')&&typeof n[k]==='object'&&treeHas(rel,n[k]));
}

function isHidden(p){return !!p&&(hidden.has(p)||serverExcluded.has(p))}
function count(n){
  if(isHidden(n._rel))return 0;
  let c=(n._trials||[]).filter(t=>!isHidden(t.rel)).length;
  for(const k of Object.keys(n)){if(!k.startsWith('_')&&typeof n[k]==='object')c+=count(n[k])}
  return c;
}
function flat(n){
  if(isHidden(n._rel))return [];
  let a=(n._trials||[]).filter(t=>!isHidden(t.rel));
  for(const k of Object.keys(n)){if(!k.startsWith('_')&&typeof n[k]==='object')a=a.concat(flat(n[k]))}
  return a;
}

function rewardChip(r){
  if(r===null||r===undefined)return '<span class="chip">reward: N/A</span>';
  const cls=r>=0.5?'reward-ok':'reward-bad';
  return `<span class="chip ${cls}">reward ${r.toFixed(2)}</span>`;
}
// running = still writing; cancelled = Harbor logged a stop; stale = silent for
// longer than the watcher's threshold, i.e. the pod died without saying so.
const ST={completed:['ok','完成'],error:['bad','异常'],running:['run','运行中'],
          cancelled:['cancel','已取消'],stale:['stale','无响应'],unknown:['unk','未知']};
function statusClass(s){return (ST[s]||ST.unknown)[0]}
function statusLabel(s){return (ST[s]||ST.unknown)[1]}
function fmtIdle(sec){
  if(sec==null)return '';
  const m=Math.floor(sec/60);
  if(m<60)return m+' 分钟';
  const h=Math.floor(m/60);
  return h<48?h+' 小时':Math.floor(h/24)+' 天';
}
function statusChip(t){
  const cls=statusClass(t.status);
  const dot=t.status==='running'?'<span class="livedot"></span>':'';
  let tip=t.status;
  if(t.status==='cancelled')tip='Harbor 记录该 trial 被取消/终止';
  else if(t.status==='stale')tip='已 '+fmtIdle(t.idle_s)+'无写入，进程可能已消失';
  else if(t.status==='running'&&t.idle_s!=null)tip=fmtIdle(t.idle_s)+'前仍在写入';
  return `<span class="chip st-${cls}" title="${a(tip)}">${dot}${e(t.completed_without_score?'完成（未评分）':statusLabel(t.status))}</span>`;
}

// Platform controls persist to the authenticated server. Loading refreshed data
// after a user change never reloads the page or discards folder/scroll state.
let exclusionQueue=Promise.resolve(),platformTreeTimer=null,platformMessage='';
function applyPlatformState(state){
  if(API&&Number(state.generation)<Number(API.generation))return false;
  API=state;
  serverExcluded=new Set(state.excluded||[]);
  CFG.excluded_labels=state.excluded_labels||{};
  hidden.clear();
  return true;
}
function refreshPlatformTree(){
  if(platformTreeTimer)clearTimeout(platformTreeTimer);
  platformTreeTimer=null;
  const controller=new AbortController();
  const timeout=setTimeout(()=>controller.abort(),15000);
  fetch(CFG.platform_api+'/tree',{cache:'no-store',signal:controller.signal})
    .then(async response=>{
      if(!response.ok)throw new Error('HTTP '+response.status);
      const data=await response.json();
      if(data.error)throw new Error(data.error);
      if(data.ready&&data.tree&&applyPlatformState(data.state)){
        TREE=data.tree;platformMessage='';needsReload=false;render();
      }else{
        platformTreeTimer=setTimeout(refreshPlatformTree,1500);
      }
    }).catch(error=>{
      platformMessage='目录设置已保存，列表更新失败：'+error+'. 请点击重试。';render();
    }).finally(()=>clearTimeout(timeout));
}
function platformExclusion(path,restore){
  exclusionQueue=exclusionQueue.then(async()=>{
    try{
      const state=await postApi(restore?'restore':'exclude',{path});
      applyPlatformState(state);
      platformMessage=restore?'正在恢复目录…':'已停止追踪，正在更新列表…';
      exclOpen=true;render();refreshPlatformTree();
    }catch(error){
      alert((restore?'恢复':'排除')+'未完成：'+error+'。请重试。');
    }
  });
  return exclusionQueue;
}

// Excluding is silent and instant: hide locally, tell the server in the
// background, never reload. A reload here would throw away the user's place in
// a long tree, so once anything is edited the auto-reload poller stands down.
function drop(path,label,ev){
  if(ev)ev.stopPropagation();
  if(CFG.platform_api)return platformExclusion(path,false);
  if(!path||hidden.has(path))return;
  hidden.add(path);
  pauseReload=true;
  if(API){
    postApi('exclude',{path}).catch(err=>{
      hidden.delete(path);render();
      alert('排除失败（后台仍在监控该目录）：'+err);
    });
  }else{
    saveHidden();
  }
  render();
}
function undrop(path,ev){
  if(ev)ev.stopPropagation();
  if(CFG.platform_api)return platformExclusion(path,true);
  const back=treeHas(path);   // present in this page's tree → can show it again
  hidden.delete(path);
  serverExcluded.delete(path);
  pauseReload=true;
  if(API){
    postApi('restore',{path}).catch(err=>alert('恢复失败：'+err));
  }else{
    saveHidden();
  }
  if(!back)needsReload=true;
  render();
}

function card(t){
  let h=`<div class="card ${statusClass(t.status)}" onclick="window.open('lwtrial_${e(slug(t))}.html','_blank')">`;
  h+=`<button class="del" title="不再监控该 trial" onclick="drop('${a(t.rel||'')}',null,event)">✕</button>`;
  h+=`<div class="ct">${e(t.task_name||t.name)}</div>`;
  if(t.development){
    const d=t.development,meta=[
      d.case_title&&'样例：'+d.case_title,
      d.submitted_by&&'提交人：'+d.submitted_by,
      d.author&&'试用人：'+d.author,
      d.submitted_at&&'任务包提交时间：'+fmtWorldTime(d.submitted_at),
    ].filter(Boolean);
    h+=`<div class="cmodel" title="${a(meta.join(' · '))}">${e(meta.join(' · '))}</div>`;
  }else h+=`<div class="cmodel">${e(t.model)} · ${e(t.agent)}</div>`;
  h+=`<div class="crow">`;
  h+=rewardChip(t.reward);
  h+=`<span class="chip">${t.n_episodes||0} steps</span>`;
  const tok=(t.n_input_tokens||0)+(t.n_output_tokens||0);
  if(tok)h+=`<span class="chip">${fmtInt(tok)} tok</span>`;
  const duration=durationLabel(t);
  if(duration)h+=`<span class="chip">${duration}</span>`;
  h+=statusChip(t);
  h+=`</div></div>`;
  return h;
}

// Folder expand/collapse is keyed on the folder's path, not on DOM identity, so
// a re-render (or a whole regenerated page) keeps whatever the user opened.
const FKEY='lw-folders:'+(CFG.root||'');
let folderOpen={};
function loadFolders(){try{folderOpen=JSON.parse(sessionStorage.getItem(FKEY)||'{}')}catch(err){folderOpen={}}}
function saveFolders(){try{sessionStorage.setItem(FKEY,JSON.stringify(folderOpen))}catch(err){}}
function isOpen(rel,depth){return (rel in folderOpen)?folderOpen[rel]:(depth<2)}
function toggleFolder(rel,el){
  const open=!el.classList.contains('open');
  folderOpen[rel]=open;saveFolders();
  el.classList.toggle('open',open);
  el.nextElementSibling.classList.toggle('open',open);
}

function node(n,depth){
  let h='';
  const items=(n._trials||[]).filter(t=>!isHidden(t.rel));
  if(items.length){h+='<div class="grid">';items.forEach(t=>h+=card(t));h+='</div>'}
  Object.keys(n).filter(k=>!k.startsWith('_')).sort().forEach(name=>{
    const sub=n[name];
    if(isHidden(sub._rel))return;
    const rel=sub._rel||name,c=count(sub),op=isOpen(rel,depth);
    h+=`<div class="folder"><div class="folder-h ${op?'open':''}" onclick="toggleFolder('${a(rel)}',this)">`;
    h+=`<span class="chev">▶</span><span class="fname">${e(name)}</span><span class="fcnt">${c} trial${c!==1?'s':''}</span>`;
    h+=`<button class="del" title="不再监控该目录" onclick="drop('${a(sub._rel||'')}',null,event)">✕</button></div>`;
    h+=`<div class="folder-c ${op?'open':''}">${node(sub,depth+1)}</div></div>`;
  });
  return h;
}

function toggleExcl(){exclOpen=!exclOpen;render()}
function exclPanel(){
  const list=exclList();
  if(!list.length&&!platformMessage)return '';
  let h=`<div class="excl${exclOpen?' open':''}"><h4 onclick="toggleExcl()">`;
  h+=`<span class="chev">▶</span>已忽略目录 <span class="n">${list.length}</span>`;
  h+=`<span class="sp"></span>`;
  if(!API)h+=`<button class="mini" onclick="event.stopPropagation();copyExcl(this)">复制排除列表</button>`;
  h+='</h4><div class="excl-b">';
  list.forEach(p=>{
    h+=`<div class="row"><span title="${e(p)}">${e((CFG.excluded_labels||{})[p]||p)}</span><button onclick="undrop('${a(p)}',event)">恢复</button></div>`;
  });
  if(platformMessage){
    h+=`<div class="note">${e(platformMessage)} <button class="mini" onclick="refreshPlatformTree()">重试更新</button></div>`;
  }
  if(needsReload){
    h+=`<div class="note">已恢复的目录不在当前页面的数据里，<button class="mini" onclick="location.reload()">刷新页面</button> 后才会重新出现。</div>`;
  }
  if(!API){
    h+=`<div class="note">静态页面无法写入后台。把上面的列表复制后粘贴到 <b>${e(CFG.state_path||'&lt;jobs_dir&gt;/.lifeviz_state.json')}</b>，watcher 每轮会重新读取该文件。</div>`;
  }
  h+='</div></div>';
  return h;
}
function copyExcl(btn){
  const payload={root:CFG.root||'',excluded:exclList()};
  copyText(JSON.stringify(payload,null,2),btn);
}

function toggleAuto(){setAuto(!autoOn());paintAuto();startLive(CFG.generation,CFG.interval_s)}
function paintAuto(){
  const b=document.getElementById('autobtn');
  if(!CFG.watch){b.style.display='none';return}
  const on=autoOn();
  b.className='theme-toggle'+(on?' on':'');
  b.textContent=on?'⟳ 自动':'⟳ 暂停';
  b.title=on?(API?'每 5s 检查后台是否有新数据':'每 '+Math.max(CFG.interval_s||60,30)+'s 刷新页面'):'自动刷新已暂停';
}

function render(){
  const all=flat(TREE);
  const done=all.filter(t=>t.reward!==null&&t.reward!==undefined);
  const pass=done.filter(t=>t.reward>=0.5).length;
  const running=all.filter(t=>t.status==='running').length;
  const dead=all.filter(t=>t.status==='cancelled'||t.status==='stale').length;
  const avg=done.length?(done.reduce((s,t)=>s+t.reward,0)/done.length):0;
  let h='<div class="stats-bar">';
  h+=`<div class="stat s-total"><div class="val">${all.length}</div><div class="lbl">Trials</div></div>`;
  h+=`<div class="stat s-pass"><div class="val">${pass}</div><div class="lbl">reward ≥ 0.5</div></div>`;
  h+=`<div class="stat s-fail"><div class="val">${done.length-pass}</div><div class="lbl">reward &lt; 0.5</div></div>`;
  h+=`<div class="stat s-avg"><div class="val">${avg.toFixed(2)}</div><div class="lbl">avg reward</div></div>`;
  if(running)h+=`<div class="stat s-run"><div class="val">${running}</div><div class="lbl">运行中</div></div>`;
  if(dead)h+=`<div class="stat s-dead"><div class="val">${dead}</div><div class="lbl">已中断</div></div>`;
  h+='</div>';
  h+=exclPanel();
  h+=node(TREE,0);
  const y=window.scrollY;
  document.getElementById('content').innerHTML=h;
  window.scrollTo(0,y);   // dropping an entry shouldn't jump the page
  paintStamp();
}

function paintStamp(){
  const t=fmtStamp((API&&API.updated_at)||CFG.updated_at||'');
  document.getElementById('stamp').textContent=
    (CFG.watch?'● ':'')+'更新于 '+t+(API?'  · live':'')+(pauseReload?'  · 已暂停自动刷新':'');
}
// The poller calls this instead of reloading once local edits exist.
window.onLiveTick=s=>{API=s;serverExcluded=new Set(s.excluded||[]);render();paintStamp()};

async function init(){
  API=CFG.platform_api?CFG:await probeApi();
  // Without the API, CFG.excluded is what the watcher had at generation time —
  // still worth listing, and it belongs in the copy-to-state-file payload.
  serverExcluded=new Set((API?API.excluded:CFG.excluded)||[]);
  if(!API)loadHidden();
  loadFolders();
  paintAuto();
  paintStamp();
  render();
  if(CFG.watch)startLive(API?API.generation:CFG.generation,CFG.interval_s);
}
init();
</script></body></html>"""


# ---- detail page ----

DETAIL_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">__THEME_HEAD__<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<title>LifeWorld Trial</title>
<style>__CSS__
.topnav .task-title{font-size:16px;font-weight:600;color:var(--fg);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.container{display:flex;min-height:calc(100vh - 59px)}
.sidebar{width:320px;min-width:320px;background:var(--sidebar-bg);border-right:1px solid var(--border);overflow-y:auto}
.main{flex:1;overflow-y:auto;padding:20px 24px 60px}
.detail-shell{flex:1;min-width:0}
.trial-tabs{position:sticky;top:50px;z-index:90;display:grid;grid-template-columns:repeat(4,minmax(120px,1fr));background:var(--bg2);border-bottom:1px solid var(--border);box-shadow:0 2px 8px rgba(15,23,42,.05)}
.trial-tab{min-height:48px;padding:7px 12px;border:0;border-bottom:3px solid transparent;background:transparent;color:var(--fg2);cursor:pointer;font:inherit;text-align:left;display:flex;align-items:center;justify-content:center;gap:7px}
.trial-tab[hidden]{display:none}.trial-tab:hover{background:var(--bg3);color:var(--fg)}.trial-tab[aria-selected="true"]{border-bottom-color:var(--blue);color:var(--blue);background:rgba(59,130,246,.055)}
.raw-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:12px 0}.raw-toolbar button[aria-pressed="true"]{border-color:var(--blue);color:var(--blue)}.raw-toolbar select{max-width:100%;background:var(--bg2);color:var(--fg);border:1px solid var(--border);padding:6px}.raw-status{color:var(--fg2);font-size:12px}.raw-preview{white-space:pre-wrap;overflow-wrap:anywhere;overflow:auto;max-height:70vh;padding:16px;background:var(--term-bg);color:var(--term-fg);border:1px solid var(--border);font:12px/1.6 monospace}.raw-toolbar button:disabled{opacity:.5;cursor:default}.raw-toolbar a.theme-toggle{text-decoration:none}
.trial-tab .tab-main{font-size:12px;font-weight:700;white-space:nowrap}.trial-tab .tab-meta{font-size:9.5px;color:var(--fg3);white-space:nowrap}.trial-tab[aria-selected="true"] .tab-meta{color:inherit;opacity:.78}
.view-heading{display:flex;align-items:flex-end;gap:14px;margin:1px 0 16px}.view-heading h1{font-size:18px;line-height:1.3}.view-heading p{color:var(--fg3);font-size:11px}.view-heading .view-count{margin-left:auto;color:var(--fg3);font-size:10.5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.view-empty{padding:42px 20px;text-align:center;color:var(--fg3);background:var(--bg2);border:1px solid var(--border);border-radius:10px}.view-empty strong{display:block;color:var(--fg2);font-size:14px;margin-bottom:4px}
.sb-sec{padding:14px 20px;border-bottom:1px solid var(--border);border-left:3px solid transparent}
.sb-sec h3{font-size:11px;text-transform:uppercase;letter-spacing:.8px;margin-bottom:8px;font-weight:700;display:flex;align-items:center;gap:8px}
.sb-sec h3 .src{font-weight:500;font-size:9.5px;letter-spacing:0;color:var(--fg3);text-transform:none}
.sb-sec.s-meta{border-left-color:var(--blue);background:rgba(59,130,246,.03)}.s-meta h3{color:var(--blue)}
.sb-sec.s-metrics{border-left-color:var(--green);background:rgba(34,197,94,.03)}.s-metrics h3{color:var(--green)}
.sb-sec .instr-h{margin:9px 0 4px;font-size:10px;letter-spacing:.5px;text-transform:uppercase;color:var(--fg3)}
.sb-sec.s-instr{border-left-color:var(--amber);background:rgba(245,158,11,.03)}.s-instr h3{color:var(--amber)}
.sb-sec.s-world{border-left-color:var(--purple);background:rgba(139,92,246,.03)}.s-world h3{color:var(--purple)}
.irow{display:flex;justify-content:space-between;padding:4px 0;font-size:13px;border-bottom:1px solid var(--row-border);gap:10px}
.irow:last-child{border-bottom:none}
.irow .k{color:var(--fg3);font-weight:500;white-space:nowrap}
.irow .v{color:var(--fg2);text-align:right;font-weight:600;font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis}
.instr{font-size:12.5px;line-height:1.7;color:var(--fg2);white-space:pre-wrap;word-wrap:break-word;max-height:340px;overflow-y:auto}
.instr.empty{color:var(--fg3);font-style:italic}
.tags{display:flex;flex-wrap:wrap;gap:4px}
.tag{font-size:10px;padding:2px 7px;border-radius:5px;background:var(--bg3);color:var(--fg2);border:1px solid var(--border);font-family:monospace}
/* timeline */
.tl{position:relative;padding-left:30px}
.tl::before{content:'';position:absolute;left:13px;top:0;bottom:0;width:2px;background:var(--border)}
.ep{position:relative;margin-bottom:6px}
.ep .dot{position:absolute;left:-23px;top:14px;width:12px;height:12px;border-radius:50%;background:var(--blue);border:2px solid var(--bg);z-index:2}
.ep.done .dot{background:var(--green)}
.ep-card{background:var(--bg2);border:1px solid var(--border);border-radius:10px;overflow:hidden}
.ep-h{display:flex;align-items:center;flex-wrap:wrap;gap:10px;padding:9px 14px;background:var(--bg3);cursor:pointer;user-select:none}
.ep-h .n{font-size:11px;font-weight:700;font-family:monospace;color:var(--fg3);min-width:64px}
.ep-h .sum{font-size:12.5px;color:var(--fg2);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ep-h .cmds{font-size:10px;color:var(--purple);font-family:monospace}
.ep-h .tool{font-size:10px;font-weight:600;font-family:monospace;color:var(--indigo);background:rgba(99,102,241,.12);border:1px solid rgba(99,102,241,.28);border-radius:5px;padding:1px 7px;white-space:nowrap;flex-shrink:0}
.ep-h .user-message-count{font-size:10px;font-weight:600;color:var(--fg);background:rgba(245,158,11,.15);border:1px solid rgba(245,158,11,.4);border-radius:5px;padding:1px 7px;white-space:nowrap;flex-shrink:0}
.ep-h .interaction-user-message{color:#9d174d;background:rgba(236,72,153,.10);border-color:rgba(190,24,93,.35)}
[data-theme="dark"] .ep-h .interaction-user-message{color:#f9a8d4;background:rgba(236,72,153,.13);border-color:rgba(249,168,212,.4)}
.ep-h .interaction-delivery{color:var(--teal);background:rgba(20,184,166,.12);border-color:rgba(20,184,166,.35)}
.ep-h .interaction-resume{color:var(--blue);background:rgba(59,130,246,.12);border-color:rgba(59,130,246,.35)}
.ep-h .interaction-timer{color:var(--purple);background:rgba(139,92,246,.12);border-color:rgba(139,92,246,.35)}
.ep-h .interaction-background{color:var(--orange);background:rgba(249,115,22,.12);border-color:rgba(249,115,22,.35)}
.ep-h .wclock .wel{opacity:.7;font-weight:400}
.ep-h .wclock{font-size:10.5px;font-family:'SFMono-Regular',Consolas,Menlo,monospace;color:var(--cyan);background:rgba(6,182,212,.1);border:1px solid rgba(6,182,212,.25);border-radius:5px;padding:1px 7px;white-space:nowrap;flex-shrink:0}
.ep-h .chev{color:var(--fg3);font-size:11px;transition:transform .15s}
.ep-card.open .ep-h .chev{transform:rotate(90deg)}
.ep-b{display:none;padding:12px 14px;border-top:1px solid var(--border)}
.ep-card.open .ep-b{display:block}
.blk{margin:8px 0}
.blk .lab{font-size:10px;text-transform:uppercase;letter-spacing:.5px;font-weight:700;margin-bottom:4px;display:flex;align-items:center;gap:10px}
.lab.a{color:var(--blue)}.lab.p{color:var(--teal)}.lab.c{color:var(--purple)}.lab.t{color:var(--fg3)}
.lab .tmeta{font-weight:500;letter-spacing:0;text-transform:none;color:var(--fg3);font-variant-numeric:tabular-nums}
.lab .terr{font-weight:600;letter-spacing:0;text-transform:none;color:var(--red)}
.lab .texp{margin-left:auto;background:var(--bg3);border:1px solid var(--border);border-radius:5px;color:var(--fg2);cursor:pointer;font-size:10px;font-family:inherit;letter-spacing:0;padding:2px 9px;text-transform:none}
.lab .texp:hover{border-color:var(--blue);color:var(--blue)}
.txt{font-size:13px;line-height:1.7;color:var(--fg2);white-space:pre-wrap;word-wrap:break-word}
/* Long observations are the norm; cap generously and let the user lift the cap
   entirely. A short cap reads as "content was truncated" even when it scrolls. */
.term{background:var(--term-bg);color:var(--term-fg);border-radius:8px;padding:12px 14px;font-family:'SFMono-Regular',Consolas,Menlo,monospace;font-size:12px;line-height:1.5;white-space:pre-wrap;word-wrap:break-word;max-height:60vh;overflow:auto}
.blk.full .term{max-height:none}
.term::-webkit-scrollbar{width:11px;height:11px}
.term::-webkit-scrollbar-track{background:rgba(255,255,255,.05);border-radius:0 8px 8px 0}
.term::-webkit-scrollbar-thumb{background:rgba(148,163,184,.45);border-radius:6px;border:2px solid transparent;background-clip:content-box}
.term::-webkit-scrollbar-thumb:hover{background:rgba(148,163,184,.75);background-clip:content-box}
.cmd{background:var(--bg3);border:1px solid var(--border);border-left:3px solid var(--purple);border-radius:0 6px 6px 0;padding:6px 12px;margin:4px 0;font-family:'SFMono-Regular',Consolas,Menlo,monospace;font-size:12.5px;color:var(--fg);white-space:pre-wrap;word-break:break-all}
.ep-h .shot-count{font-size:10px;color:var(--pink);font-family:monospace;white-space:nowrap}
.media-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.media-shot{display:block;width:100%;padding:0;overflow:hidden;text-align:left;background:var(--bg3);border:1px solid var(--border);border-radius:8px;cursor:zoom-in;color:var(--fg2)}
.media-shot:hover{border-color:var(--blue);box-shadow:0 5px 18px rgba(15,23,42,.14)}
.media-shot img{display:block;width:100%;height:auto;max-height:440px;object-fit:contain;background:#0b0e16}
.media-shot span{display:block;padding:6px 9px;font-size:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lightbox{display:none;position:fixed;inset:0;z-index:500;background:rgba(3,7,18,.92);padding:32px;align-items:center;justify-content:center;cursor:zoom-out}
.lightbox.open{display:flex}
.lightbox figure{max-width:96vw;max-height:94vh;text-align:center}
.lightbox img{display:block;max-width:96vw;max-height:88vh;object-fit:contain;border-radius:8px;box-shadow:0 20px 70px rgba(0,0,0,.55)}
.lightbox figcaption{margin-top:9px;color:#dbe4f0;font-size:12px}
.lightbox-close{position:fixed;top:15px;right:20px;border:0;background:transparent;color:white;font-size:34px;cursor:pointer}
/* final verifier settlement */
.task-kv{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:6px 16px;margin:8px 0 12px}.task-kv dt{color:var(--fg2);font-size:13px}.task-kv dd{margin:0;white-space:pre-wrap;word-break:break-word}.task-description-tabs{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 20px}.task-description-tabs button{background:var(--bg2);color:var(--fg);border:1px solid var(--border);border-radius:8px;padding:9px 15px;cursor:pointer}.task-description-tabs button[aria-pressed="true"]{border-color:var(--purple);box-shadow:inset 0 -2px var(--purple)}
.runtime-summary{padding:14px 18px;margin:0 0 18px;border:1px solid var(--border);border-left:3px solid var(--blue);border-radius:8px;background:var(--bg2)}.runtime-summary p{margin-top:8px}.world-event{padding:14px;margin:12px 0;border:1px solid var(--border);border-radius:8px;overflow-wrap:anywhere}.world-event time{color:var(--fg3);font-size:12px}.task-source-text{max-height:none;font-size:13px;line-height:1.8}.score-link{border:0;background:transparent;cursor:pointer;font:inherit;text-decoration:underline}.progress-action{overflow-wrap:anywhere}
.scorecard-card{background:var(--bg2);border:1px solid var(--border);border-top:3px solid var(--purple);border-radius:10px;margin-bottom:18px;overflow:hidden}
.scorecard-head{display:flex;align-items:flex-start;gap:16px;padding:17px 18px;background:linear-gradient(135deg,rgba(139,92,246,.08),rgba(59,130,246,.04));border-bottom:1px solid var(--border)}
.scorecard-head-main{min-width:0;flex:1}.scorecard-kicker{font-size:9.5px;font-weight:700;letter-spacing:.9px;text-transform:uppercase;color:var(--purple)}
.scorecard-head h2{font-size:16px;line-height:1.35;margin-top:2px}.scorecard-source{margin-top:3px;color:var(--fg3);font:10px/1.4 'SFMono-Regular',Consolas,monospace;word-break:break-all}
.sc-status{display:flex;align-items:center;flex-wrap:wrap;gap:6px;justify-content:flex-end}.sc-pill{display:inline-flex;align-items:center;padding:3px 9px;border:1px solid var(--border);border-radius:12px;background:var(--bg3);font-size:10px;font-weight:700;white-space:nowrap}
.sc-pill.good{color:var(--green);border-color:rgba(34,197,94,.32);background:rgba(34,197,94,.1)}.sc-pill.warn{color:var(--amber);border-color:rgba(245,158,11,.32);background:rgba(245,158,11,.1)}.sc-pill.bad{color:var(--red);border-color:rgba(239,68,68,.32);background:rgba(239,68,68,.1)}.sc-pill.muted{color:var(--fg3)}
.sc-body{padding:16px 18px 18px}.sc-summary{display:grid;grid-template-columns:repeat(4,minmax(135px,1fr));gap:9px;margin-bottom:17px}.sc-summary-item{padding:11px 12px;background:var(--bg3);border:1px solid var(--border);border-radius:8px}.sc-summary-item .k{font-size:9.5px;color:var(--fg3);letter-spacing:.45px;text-transform:uppercase}.sc-summary-item .v{margin-top:2px;font-size:17px;font-weight:700;font-variant-numeric:tabular-nums}.sc-summary-item .sub{margin-top:2px;color:var(--fg3);font-size:10px;line-height:1.35;word-break:break-word}
.sc-section{margin-top:18px}.sc-section-title{display:flex;align-items:baseline;gap:8px;margin-bottom:8px;font-size:12px;font-weight:700;color:var(--fg)}.sc-section-title .hint{font-size:10px;font-weight:400;color:var(--fg3)}
.sc-table-wrap{overflow:auto;border:1px solid var(--border);border-radius:8px}.sc-table{width:100%;border-collapse:collapse;font-size:11.5px}.sc-table th{padding:7px 9px;text-align:left;background:var(--bg3);color:var(--fg3);font-size:9.5px;text-transform:uppercase;letter-spacing:.45px;white-space:nowrap}.sc-table td{padding:8px 9px;border-top:1px solid var(--row-border);vertical-align:top;color:var(--fg2)}.sc-table .num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.sc-table .strong{font-weight:700;color:var(--fg)}
.sc-rule-hit td{background:rgba(245,158,11,.045)}.sc-code{font:10.5px/1.5 'SFMono-Regular',Consolas,monospace;color:var(--fg2);white-space:pre-wrap;word-break:break-word}.sc-calculation{display:grid;gap:2px}.sc-calculation .error{color:var(--red)}.sc-calculation .reason{color:var(--fg3)}
.sc-components{display:grid;gap:10px}.sc-component{border:1px solid var(--border);border-radius:8px;overflow:hidden}.sc-component-head{display:flex;align-items:center;gap:12px;padding:9px 11px;background:var(--bg3)}.sc-component-name{font-weight:700;flex:1}.sc-component-desc{color:var(--fg3);font-size:10.5px}.sc-component-score{font-weight:700;color:var(--purple);font-variant-numeric:tabular-nums;white-space:nowrap}
.sc-failures{border-left:3px solid var(--red);background:rgba(239,68,68,.055);padding:9px 11px}.sc-failure{padding:6px 0;border-bottom:1px solid var(--row-border)}.sc-failure:last-child{border-bottom:0}.sc-failure strong{color:var(--red)}.sc-failure-meta{color:var(--fg3);font-size:10px;margin-top:2px}
.sc-more{margin-top:11px;border:1px solid var(--border);border-radius:8px;background:var(--bg2)}.sc-more>summary{cursor:pointer;padding:9px 11px;font-size:11px;font-weight:700;color:var(--fg2);user-select:none}.sc-more[open]>summary{border-bottom:1px solid var(--border)}.sc-more-body{padding:10px}.sc-json{max-height:480px;overflow:auto;padding:10px;border-radius:6px;background:var(--term-bg);color:var(--term-fg);font:10.5px/1.5 'SFMono-Regular',Consolas,monospace;white-space:pre-wrap;word-break:break-word}
.sc-empty{padding:18px;color:var(--fg3)}.sc-empty strong{display:block;color:var(--fg2);margin-bottom:3px}.sc-judge{padding:10px 11px;border-bottom:1px solid var(--row-border)}.sc-judge:last-child{border-bottom:0}.sc-judge h4{font-size:11.5px;margin-bottom:5px}.sc-criterion{padding:5px 0;border-top:1px solid var(--row-border)}
@media(max-width:1100px){.sc-summary{grid-template-columns:repeat(2,minmax(135px,1fr))}}
.metrics-bar{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:16px 20px;margin-bottom:18px;display:flex;flex-wrap:wrap;gap:24px;justify-content:space-around}
.recording-card{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:14px;margin-bottom:18px}
.recording-head{display:flex;align-items:center;gap:10px;margin-bottom:10px}
.recording-head h3{font-size:13px;letter-spacing:.2px}
.recording-meta{margin-left:auto;color:var(--fg3);font-size:11px;font-variant-numeric:tabular-nums}
.recording-state{padding:2px 8px;border-radius:9px;background:var(--bg3);color:var(--fg2);font-size:10px}
.recording-rate{display:flex;align-items:center;gap:6px;color:var(--fg3);font-size:11px;white-space:nowrap}
.recording-rate select{appearance:auto;background:var(--bg3);border:1px solid var(--border);border-radius:6px;color:var(--fg);font:inherit;padding:3px 7px;cursor:pointer}
.recording-rate select:focus{outline:2px solid rgba(59,130,246,.28);border-color:var(--blue)}
.recording-card video,.recording-card .recording-poster{display:block;width:100%;max-height:72vh;border-radius:8px;background:#05070b;object-fit:contain}
.recording-live-grid{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(280px,.7fr);gap:10px;align-items:stretch}
.recording-live-grid img{display:block;width:100%;height:100%;min-height:280px;max-height:72vh;border-radius:8px;background:#05070b;object-fit:contain}
.recording-live-terminal{min-width:0;border:1px solid var(--border);border-radius:8px;background:var(--term-bg);display:flex;flex-direction:column;overflow:hidden}
.recording-live-terminal .lab{padding:8px 11px;color:var(--teal);font-size:10px;text-transform:uppercase;letter-spacing:.6px;border-bottom:1px solid rgba(148,163,184,.18)}
.recording-live-terminal pre{flex:1;min-height:0;max-height:72vh;overflow:auto;padding:11px;color:var(--term-fg);font:11px/1.45 'SFMono-Regular',Consolas,Menlo,monospace;white-space:pre-wrap;word-break:break-word}
.recording-note{padding:24px;text-align:center;color:var(--fg3);background:var(--bg3);border-radius:8px}
.recording-error{margin-top:9px;color:var(--red);font-size:11px;white-space:pre-wrap}
.mi{text-align:center}.mi .v{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums}.mi .l{font-size:10px;color:var(--fg3);text-transform:uppercase;letter-spacing:.5px;margin-top:2px}
.mi .sub{font-size:10px;color:var(--fg3);margin-top:4px;font-variant-numeric:tabular-nums}
.mi.reward .v{color:var(--green)}.mi.steps .v{color:var(--blue)}.mi.tok .v{color:var(--purple)}.mi.dur .v{color:var(--teal)}.mi.world .v{color:var(--cyan)}
.mi.world{min-width:150px}.mi.world .sub{font-size:11px;color:var(--fg3);margin-top:4px;font-variant-numeric:tabular-nums}.user-turn{border-left:3px solid var(--amber);padding-left:14px}.user-turn .lab.u{color:var(--amber);text-transform:none}.user-turn[data-origin="scheduled_task"]{border-left-color:var(--mint)}.user-turn[data-origin="scheduled_task"] .lab.u{color:var(--mint)}.user-turn[data-origin="background_process"]{border-left-color:var(--fg2)}.user-turn[data-origin="background_process"] .lab.u{color:var(--fg2)}.user-turn[data-origin="harness_task"]{border-left-color:var(--fg3)}.user-turn[data-origin="harness_task"] .lab.u{color:var(--fg3)}
@media(max-width:900px){.container{flex-direction:column}.sidebar{width:100%;min-width:100%;max-height:300px;border-right:none;border-bottom:1px solid var(--border)}.recording-head{flex-wrap:wrap}.recording-meta{margin-left:0}.recording-rate{margin-left:auto}.recording-live-grid{grid-template-columns:1fr}.recording-live-terminal pre{max-height:360px}}
@media(max-width:900px){.detail-shell{width:100%}.trial-tabs{top:50px}.main{padding:16px 14px 50px}}
@media(max-width:620px){.trial-tabs{grid-template-columns:repeat(4,1fr)}.trial-tab{min-width:0;padding:8px 4px}.trial-tab .tab-main{font-size:10.5px}.trial-tab .tab-meta{display:none}.view-heading{align-items:flex-start;flex-direction:column;gap:2px}.view-heading .view-count{margin-left:0}}

.score-file-card{margin:12px 0;padding:18px;border:1px solid var(--border);border-radius:10px;background:var(--bg2)}.score-review{font-size:14px;line-height:1.7}.score-overview{display:flex;align-items:center;justify-content:space-between;gap:24px;border:1px solid var(--border);border-radius:14px;padding:28px;background:linear-gradient(120deg,var(--bg2),var(--bg3));border-left:5px solid var(--green)}.score-invalid{border-left-color:var(--red)}.score-eyebrow{font-size:12px;color:var(--fg2);font-weight:700}.score-overview h2{font-size:23px;margin:5px 0}.score-overview p,.sc-muted{color:var(--fg2)}.score-total{font-size:46px;font-weight:800;white-space:nowrap;font-variant-numeric:tabular-nums}.score-total small{display:block;font-size:14px;text-align:right;font-weight:500}.score-section{margin:30px 0}.score-section>h3{font-size:19px;margin-bottom:14px}.score-component-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}.score-component-grid>a{display:flex;flex-direction:column;gap:8px;background:var(--bg2);border:1px solid var(--border);padding:18px;border-radius:10px;text-decoration:none;color:var(--fg)}.score-component-grid>a:hover{border-color:var(--blue)}.score-component-grid span{font-size:27px;font-weight:750}.score-component-grid small,.score-item header small{color:var(--fg2);font-size:12px;font-weight:400}.score-component{scroll-margin-top:130px;margin:24px 0 38px}.score-line{display:flex;justify-content:space-between;align-items:baseline;gap:16px;flex-wrap:wrap}.score-item{margin:14px 0;background:var(--bg2);border:1px solid var(--border);border-left:4px solid var(--fg3);border-radius:12px;overflow:hidden}
/* Tone carries how fully the item scored. An item nobody judged stays neutral
   rather than red: "not scored" and "scored zero" are different facts. */
.score-item.tone-full{border-left-color:var(--green)}.score-item.tone-partial{border-left-color:var(--amber)}.score-item.tone-zero{border-left-color:var(--red)}.score-item.tone-unknown{border-left-color:var(--fg3)}
.score-item>header{display:flex;align-items:center;gap:14px;background:var(--bg3);padding:14px 18px;cursor:pointer;user-select:none}
.score-item>header .chev{color:var(--fg3);font-size:12px;transition:transform .15s;flex-shrink:0}
.score-item.open>header .chev{transform:rotate(90deg)}
.score-item-title{flex:1;min-width:0}.score-item h4{font-size:16px}
.score-item .sc-pill.tone{flex-shrink:0;font-size:11px;padding:2px 9px;border-radius:20px;border:1px solid currentColor;font-weight:600;white-space:nowrap}
/* A rule states its consequence instead of a score, so its pill carries the
   whole message and the header has no number column to balance against. */
.score-rule-item>header .sc-pill.tone{font-size:12px;padding:3px 12px}
.score-item.tone-full .sc-pill.tone{color:var(--green)}.score-item.tone-partial .sc-pill.tone{color:var(--amber)}.score-item.tone-zero .sc-pill.tone{color:var(--red)}.score-item.tone-unknown .sc-pill.tone{color:var(--fg3)}
.score-points{font-size:24px;font-weight:750;white-space:nowrap;flex-shrink:0}
.score-item.tone-full .score-points{color:var(--green)}.score-item.tone-partial .score-points{color:var(--amber)}.score-item.tone-zero .score-points{color:var(--red)}
.score-points small{font-size:13px;font-weight:500}
.score-item-body{display:none}.score-item.open .score-item-body{display:block}
.score-rule,.score-basis,.score-verdict,.score-judgement{padding:16px 20px;border-top:1px solid var(--border)}.score-rule p,.score-verdict p{margin-top:5px}
/* One coloured label per section, so rule / judgement / evidence / conclusion
   are told apart by colour before they are read. */
.score-lab{display:block;font-size:10.5px;text-transform:uppercase;letter-spacing:.6px;margin-bottom:6px}
.score-lab.rule{color:var(--blue)}.score-lab.verdict{color:var(--purple)}.score-lab.basis{color:var(--teal)}
/* The rubric is part of the rule, not of the verdict beside it: indented under
   the rule it qualifies, which is what the flat layout could not show. */
.score-rubric{list-style:decimal;margin:10px 0 0;padding-left:26px;display:grid;gap:8px}
.score-rubric>li{padding:9px 12px;background:var(--bg);border:1px solid var(--border);border-left:3px solid var(--fg3);border-radius:7px}
.score-rubric>li.tone-full{border-left-color:var(--green)}.score-rubric>li.tone-partial{border-left-color:var(--amber)}.score-rubric>li.tone-zero{border-left-color:var(--red)}
.score-rubric>li p{margin-top:4px;color:var(--fg2)}
.score-cap{margin-top:12px;padding:10px 12px;background:var(--bg);border:1px solid var(--border);border-left:3px solid var(--amber);border-radius:7px}
.score-criterion{margin:9px 0;padding:12px 14px;background:var(--bg);border:1px solid var(--border);border-left:3px solid var(--fg3);border-radius:8px}
.score-criterion.tone-full{border-left-color:var(--green)}.score-criterion.tone-partial{border-left-color:var(--amber)}.score-criterion.tone-zero{border-left-color:var(--red)}
.score-criterion>p{margin-top:5px;color:var(--fg2)}.score-evidence{display:grid;gap:7px;margin:9px 0}.score-fact{border:1px solid var(--border);border-radius:7px;background:var(--bg)}.score-fact>summary{display:flex;justify-content:space-between;gap:20px;cursor:pointer;padding:10px 12px}.score-fact>summary:before{content:'▸';color:var(--fg2)}.score-fact[open]>summary:before{content:'▾'}.score-fact>summary span{flex:1}.score-fact>summary strong{max-width:65%;overflow-wrap:anywhere;text-align:right;font-weight:600}.score-fact-body{padding:12px;border-top:1px solid var(--border)}.record-diagnosis{margin:12px 0;padding:14px;background:var(--bg2);border-radius:8px}.record-diagnosis dl{display:grid;grid-template-columns:140px minmax(0,1fr);gap:6px 12px}.record-diagnosis dd{margin:0;overflow-wrap:anywhere;white-space:pre-wrap}.record-diagnosis dt{color:var(--fg2)}.score-review pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:450px;overflow:auto;font:12px/1.6 monospace}.score-review small{overflow-wrap:anywhere}.score-raw{margin:12px 0;padding:12px 20px;border:1px solid var(--border);border-radius:8px;color:var(--fg2)}.score-raw summary{cursor:pointer;font-size:12px}.score-raw pre{margin-top:12px}.score-alert{border:1px solid var(--red);padding:20px;border-radius:10px;margin:15px 0;background:var(--bg2)}.score-alert p{margin-top:12px}.score-aggregation{padding:24px;background:var(--bg2);border:1px solid var(--border);border-radius:12px}.score-aggregation ol{padding-left:22px}.score-aggregation li{margin:10px 0}.score-review summary:focus-visible,.score-component-grid a:focus-visible{outline:3px solid var(--blue);outline-offset:3px}@media(max-width:760px){.score-overview{padding:20px;align-items:flex-start;flex-direction:column}.score-total small{text-align:left}.score-item>header{padding:14px;gap:10px}.score-rule,.score-basis,.score-verdict,.score-criterion{padding:14px}.score-fact>summary{flex-wrap:wrap;gap:8px}.score-fact>summary strong{max-width:100%;text-align:left}.score-component-grid{grid-template-columns:1fr}}

__PROGRESS_CSS__
</style></head><body>
<div class="topnav"><span class="title">LIFEWORLD TRIAL</span><span class="task-title" id="tt"></span>
<span class="stamp" id="stamp"></span>
<button type="button" class="badge" id="rb" onclick="openScoreDetails()" title="查看得分、扣分原因与证据"></button>
<button class="theme-toggle" id="autobtn" onclick="toggleAuto()" title="自动刷新">⟳</button>
__THEME_BUTTON__</div>
<div class="container"><aside class="sidebar" id="sb"></aside><section class="detail-shell">
<nav class="trial-tabs" role="tablist" aria-label="Trial detail views" onkeydown="tabKey(event)">
<button type="button" class="trial-tab" id="tab-trajectory" data-view="trajectory" role="tab" aria-selected="true" aria-controls="main" onclick="navigateView('trajectory')"><span class="tab-main">具体轨迹</span><span class="tab-meta" id="tab-meta-trajectory"></span></button>
<button type="button" class="trial-tab" id="tab-video" data-view="video" role="tab" aria-selected="false" aria-controls="main" onclick="navigateView('video')"><span class="tab-main">视频</span><span class="tab-meta" id="tab-meta-video"></span></button>
<button type="button" class="trial-tab" id="tab-scoring" data-view="scoring" role="tab" aria-selected="false" aria-controls="main" onclick="navigateView('scoring')"><span class="tab-main">任务说明</span><span class="tab-meta" id="tab-meta-scoring"></span></button>
<button type="button" class="trial-tab" id="tab-vm" data-view="vm" role="tab" aria-selected="false" aria-controls="vm-panel" onclick="navigateView('vm')" hidden><span class="tab-main">虚拟机</span></button>
</nav><main class="main" id="main" role="tabpanel" aria-live="polite" aria-labelledby="tab-trajectory"></main><div id="vm-panel" role="tabpanel" aria-labelledby="tab-vm" hidden></div></section></div>
<div class="lightbox" id="lightbox" onclick="closeShot(event)"><button class="lightbox-close" onclick="closeShot()" aria-label="Close">×</button><figure><img id="lightbox-img" alt=""><figcaption id="lightbox-cap"></figcaption></figure></div>
<script>
let T=__TRIAL_JSON__;
const CFG=__CFG_JSON__;
const DETAIL_VIEWS=['trajectory','video','scoring',...(CFG.vm_url?['vm']:[])];
let vmFrame=null;document.getElementById('tab-vm').hidden=!CFG.vm_url;
const viewStates=new Map();
const viewCache=new Map();
let renderedView=null,detailRevision=0,lastDetailRefresh=Date.now();
function viewFromHash(){
  const value=String(location.hash||'').replace(/^#/,'');
  return DETAIL_VIEWS.includes(value)?value:'trajectory';
}
let activeView=viewFromHash();
function paintTabs(){
  document.querySelectorAll('.trial-tab').forEach(button=>{
    const selected=button.dataset.view===activeView;
    button.setAttribute('aria-selected',selected?'true':'false');
  });
  const panel=document.getElementById('main');
  if(panel)panel.setAttribute('aria-labelledby','tab-'+activeView);
  const components=Object.keys((T.scorecard&&T.scorecard.components)||{}).length;
  const rules=((T.scorecard&&T.scorecard.rules)||[]).length;
  document.getElementById('tab-meta-trajectory').textContent=(T.n_episodes||(T.episodes||[]).length)+' episodes';
  document.getElementById('tab-meta-video').textContent=T.recording?(T.recording.status==='disabled'?'未开启':T.recording.status||'available'):'无录像';
  document.getElementById('tab-meta-scoring').textContent=T.task_explanation?.available?((T.task_explanation.apps||[]).length+' 个软件 · '+(T.task_explanation.actors||[]).length+' 个角色'):'任务配置不可读';
}
function selectView(view,updateHash=false){
  if(!DETAIL_VIEWS.includes(view))view='trajectory';
  if(view!==activeView){
    viewStates.set(activeView,captureViewState());
    activeView=view;
  }
  if(updateHash&&location.hash!=='#'+view)history.pushState(null,'','#'+view);
  paintTabs();
  renderActiveView(viewStates.get(view)||null);
}
function navigateView(view){
  selectView(view,true);
  // Navigation uses the snapshot already on screen. Slow artifact reads are
  // independent of tab selection and can never send a later click backwards.
  if(CFG.snapshot_url&&view!=='vm'&&Date.now()-lastDetailRefresh>10000)
    requestAnimationFrame(()=>refreshTrial());
}
function tabKey(event){
  if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
  event.preventDefault();
  const current=Math.max(0,DETAIL_VIEWS.indexOf(activeView));
  const next=event.key==='Home'?0:event.key==='End'?DETAIL_VIEWS.length-1:(current+(event.key==='ArrowRight'?1:-1)+DETAIL_VIEWS.length)%DETAIL_VIEWS.length;
  const button=document.getElementById('tab-'+DETAIL_VIEWS[next]);
  if(button)button.focus();
  navigateView(DETAIL_VIEWS[next]);
}
window.addEventListener('hashchange',()=>selectView(viewFromHash(),false));
function e(s){const d=document.createElement('div');d.textContent=(s===null||s===undefined)?'':(''+s);return d.innerHTML}
function fmtInt(x){return x===null||x===undefined?'N/A':Number(x).toLocaleString()}
function totalTokens(){
  const values=[T.n_input_tokens,T.n_cache_tokens,T.n_output_tokens].filter(v=>v!==null&&v!==undefined);
  return values.length?values.reduce((sum,value)=>sum+Number(value),0):null;
}
__LIVE_JS__

function sidebar(){
  let s='';
  s+='<div class="sb-sec s-meta"><h3>Trial</h3>';
  s+=`<div class="irow"><span class="k">${T.development?'版本':'Task'}</span><span class="v">${e(T.task_name)}</span></div>`;
  if(T.development){
    const d=T.development;
    for(const [label,key] of [['样例','case_title'],['提交人','submitted_by'],['任务包提交时间','submitted_at'],['试用人','author']]){
      const value=key==='submitted_at'?fmtWorldTime(d[key]):d[key];
      if(value)s+=`<div class="irow"><span class="k">${e(label)}</span><span class="v">${e(value)}</span></div>`;
    }
    if(d.build_url)s+=`<div class="irow"><a href="${e(d.build_url)}">查看软件版本</a></div>`;
  }
  if(T.trial_started_at)s+=`<div class="irow"><span class="k">Trial启动时间</span><span class="v">${e(fmtWorldTime(T.trial_started_at))}</span></div>`;
  s+=`<div class="irow"><span class="k">Agent</span><span class="v">${e(T.agent)}</span></div>`;
  s+=`<div class="irow"><span class="k">Model</span><span class="v" title="${e(T.model)}">${e(T.model)}</span></div>`;
  if(T.path)s+=`<div class="irow"><span class="k">Path</span><span class="v" style="font-size:10px;word-break:break-all;opacity:.7" title="${e(T.path)}">${e(T.path)}</span></div>`;
  const SL={completed:'运行结束',error:'异常',running:'运行中',cancelled:'已取消',stale:'无响应',unknown:'未知'};
  const sc={cancelled:'var(--fg3)',stale:'var(--orange)',error:'var(--red)',running:'var(--amber)'}[T.status]||'';
  s+=`<div class="irow"><span class="k">Status</span><span class="v"${sc?` style="color:${sc}"`:''} title="${e(T.status)}">`
    +`${T.status==='running'?'<span class="livedot"></span>':''}${e(T.completed_without_score?'完成（未评分）':SL[T.status]||T.status)}</span></div>`;
  if(T.scorecard_status){
    const outcomeTone=scorecardTone(T.scorecard_status,T.termination_reasons);
    const outcomeColor={good:'var(--green)',warn:'var(--amber)',bad:'var(--red)'}[outcomeTone]||'var(--fg2)';
    s+=`<div class="irow"><span class="k">Outcome</span><span class="v" style="color:${outcomeColor}" title="${e(T.scorecard_status)}">${e(scorecardStatusLabel(T.scorecard_status,T.termination_reasons))}</span></div>`;
    if(T.scorecard)s+=`<div class="irow"><span class="k">Valid</span><span class="v">${T.scorecard.valid===true?'yes':'no'}</span></div>`;
  }
  if(T.task_explanation?.version)s+=`<div class="irow"><span class="k">任务包版本</span><span class="v">${e(T.task_explanation.version)}</span></div>`;
  if(T.runtime_evidence?.termination)s+=`<div class="irow"><span class="k">终止记录</span><span class="v">${e(T.runtime_evidence.termination.action||T.runtime_evidence.termination.reason||'已记录')}</span></div>`;
  if(T.exception)s+=`<div class="irow"><span class="k">Error</span><span class="v" style="color:var(--red)">${e(T.exception)}</span></div>`;
  s+='</div>';
  s+='<div class="sb-sec s-metrics"><h3>得分与运行指标</h3>';
  const r=T.reward;
  s+=`<div class="irow"><span class="k">Reward</span><button type="button" class="v score-link" onclick="openScoreDetails()" title="查看评分依据" style="color:${r!=null&&r>=0.5?'var(--green)':'var(--red)'}">${r!=null?r.toFixed(3):'未评分'}</button></div>`;
  s+=`<div class="irow"><span class="k">Episodes</span><span class="v">${T.n_episodes||0}</span></div>`;
  s+=`<div class="irow"><span class="k">Screenshots</span><span class="v">${fmtInt(T.n_images)}</span></div>`;
  s+=`<div class="irow"><span class="k">Input tok</span><span class="v">${fmtInt(T.n_input_tokens)}</span></div>`;
  s+=`<div class="irow"><span class="k">Cache tok</span><span class="v">${fmtInt(T.n_cache_tokens)}</span></div>`;
  s+=`<div class="irow"><span class="k">Output tok</span><span class="v" title="${e(T.token_source||'unknown source')}">${fmtInt(T.n_output_tokens)}</span></div>`;
  if(T.usage_error)s+=`<div class="irow"><span class="k">Usage</span><span class="v">${e(T.usage_error)}</span></div>`;
  else if(T.usage_complete===false)s+=`<div class="irow"><span class="k">Usage</span><span class="v">Partial · ${fmtInt(T.unknown_requests)} requests / ${fmtInt(T.unmeasured_provider_attempts)} attempts unmeasured</span></div>`;
  if(T.cost_complete===false)s+=`<div class="irow"><span class="k">Cost coverage</span><span class="v">Partial / unmeasured</span></div>`;
  const duration=durationLabel(T);
  if(duration)s+=`<div class="irow"><span class="k">Duration</span><span class="v">${duration}</span></div>`;
  s+='</div>';
  // Shown for running trials too: the counters below come from the episodes,
  // not from the verifier's world_state.json (which only exists at the end).
  const ws=T.world_state;
  s+=`<div class="sb-sec s-world"><h3>World<span class="src">${ws?'final':'live'}</span></h3>`;
  s+=`<div class="irow"><span class="k">Tool calls</span><span class="v">${fmtInt(T.n_tool_calls)}</span></div>`;
  // Two rows, because the acts differ: asking hands a decision back to the user,
  // replying answers something they already asked. A run that only replies never
  // interrupted anyone, which a single merged count would hide.
  s+=`<div class="irow"><span class="k">Ask user</span><span class="v"${T.n_ask_user?' style="color:var(--amber)"':''}>${fmtInt(T.n_ask_user)}</span></div>`;
  s+=`<div class="irow" title="Received user messages and successful question responses; includes ${fmtInt(T.n_proactive_user)} proactive messages"><span class="k">Reply user</span><span class="v">${fmtInt(T.n_reply_user)}</span></div>`;
  s+=`<div class="irow"><span class="k">Proactive user</span><span class="v">${fmtInt(T.n_proactive_user)}</span></div>`;
  if(ws){
    s+=`<div class="irow"><span class="k">Apps</span><span class="v">${(ws.apps||[]).length}</span></div>`;
    s+=`<div class="irow"><span class="k">Systems</span><span class="v">${(ws.systems||[]).length}</span></div>`;
    if(ws.account)s+=`<div class="irow"><span class="k">Balance</span><span class="v">¥${fmtInt(ws.account.bank_balance)}</span></div>`;
  }
  s+='</div>';
  // Everything about the *task* in one place: who it is for, when the world
  // starts, how far it ran, and what was actually asked. Kept together because
  // the instruction quotes absolute dates ("9月28日出发") that mean nothing
  // without the world's start date sitting next to them.
  s+='<div class="sb-sec s-instr"><h3>任务</h3>';
  if(T.persona&&Object.keys(T.persona).length){
    const pr=T.persona;
    const who=[pr.name,pr.age?pr.age+'岁':'',pr.occupation].filter(Boolean).join(' · ');
    if(who)s+=`<div class="irow"><span class="k">委托人</span><span class="v" title="${e(who)}">${e(who)}</span></div>`;
    if(pr.city)s+=`<div class="irow"><span class="k">城市</span><span class="v">${e(pr.city)}</span></div>`;
  }
  if(T.world_start)s+=`<div class="irow"><span class="k">World start</span><span class="v">${e(fmtWorldTime(T.world_start))}</span></div>`;
  if(T.world_runtime_start)s+=`<div class="irow"><span class="k">Runtime start</span><span class="v">${e(fmtWorldTime(T.world_runtime_start))}</span></div>`;
  if(T.world_time)s+=`<div class="irow"><span class="k">Last recorded operation</span><span class="v">${e(fmtWorldTime(T.world_time))}</span></div>`;
  if(T.evidence_cut){const c=T.evidence_cut;s+=`<div class="irow"><span class="k">最终证据时间</span><span class="v">${e(fmtWorldTime(c.world_time))}</span></div>`;s+=`<details><summary>证据快照</summary><p>已接受的在途操作可能在 Agent 结束回复后完成；验收以冻结快照为准，最后操作时间不等于快照时间。</p><p>事件位置：${e(c.event_offset)}；提交数：${e(c.commit_count)}</p><p style="overflow-wrap:anywhere">快照 SHA256：${e(c.sha256||'')}</p><p>采集时刻：${e(fmtWorldTime(c.captured_at)||'未记录')}</p></details>`;}
  if(T.world_elapsed_s!=null)s+=`<div class="irow"><span class="k">World elapsed</span><span class="v">${e(fmtElapsed(T.world_elapsed_s))}</span></div>`;
  s+='<div class="instr-h">Instruction</div>';
  s+=T.instruction
    ? `<div class="instr">${e(T.instruction)}</div>`
    : `<div class="instr empty">未找到 instruction（任务目录 ${e(T.task_path||'?')} 不可读，且 agent 提示词中未匹配到任务描述）。</div>`;
  s+='</div>';
  document.getElementById('sb').innerHTML=s;
}

// Elapsed World time uses the engine origin, including opening history.
// Always all three units, even
// at zero: a run whose whole span is fourteen minutes should say so plainly
// rather than collapse to a bare "0".
function fmtElapsed(sec){
  if(sec==null)return '';
  const sign=sec<0?'-':'';sec=Math.abs(sec);
  const d=Math.floor(sec/86400), h=Math.floor(sec%86400/3600), m=Math.floor(sec%3600/60);
  return `${sign}${d}d ${h}h ${m}m`;
}
__TIME_JS__
function receiptClock(ep){
  if(!ep.world_time||ep.world_time_source!=='native_output')return '<span class="wclock receipt-clock missing">World 时间未记录</span>';
  const absolute=fmtWorldTime(ep.world_time),elapsed=ep.elapsed_s==null?'':`${fmtElapsed(ep.elapsed_s)} `;
  const result=ep.tool_result_world_time?`；工具返回：${fmtWorldTime(ep.tool_result_world_time)}`:'';
  return `<span class="wclock receipt-clock" title="World 时间：${e(absolute)}${e(result)}">🕐 ${e(elapsed)}<span class="wel">(${e(absolute)})</span></span>`;
}

function cmdSummary(ep){
  if(ep.commands&&ep.commands.length){
    return ep.commands.map(c=>(c.keystrokes||'').trim()).filter(Boolean).join(' ; ').slice(0,90);
  }
  return (ep.analysis||ep.plan||'').slice(0,90);
}

function toggleTerm(btn){
  const blk=btn.parentElement.parentElement;
  btn.textContent=blk.classList.toggle('full')?'收起':'展开全部';
}
function termBlock(ep){
  const t=ep.terminal;
  if(!t)return '';
  const lines=t.split('\n').length;
  let h='<div class="blk"><div class="lab t">Observation / tool result';
  h+=`<span class="tmeta">${fmtInt(lines)} 行 · ${fmtInt(t.length)} 字符</span>`;
  if(ep.tool_error)h+='<span class="terr">tool error</span>';
  if(lines>28)h+='<button class="texp" onclick="toggleTerm(this)">展开全部</button>';
  h+=`</div><div class="term">${e(t)}</div></div>`;
  return h;
}

function openShot(card){
  const image=card.querySelector('img');
  document.getElementById('lightbox-img').src=image.src;
  document.getElementById('lightbox-img').alt=image.alt||'';
  document.getElementById('lightbox-cap').textContent=card.dataset.caption||image.alt||'';
  document.getElementById('lightbox').classList.add('open');
  document.body.style.overflow='hidden';
}
function closeShot(event){
  if(event&&event.target!==event.currentTarget)return;
  document.getElementById('lightbox').classList.remove('open');
  document.getElementById('lightbox-img').src='';
  document.body.style.overflow='';
}
document.addEventListener('keydown',event=>{if(event.key==='Escape')closeShot()});
function mediaBlock(ep){
  const images=ep.images||[];
  if(!images.length)return '';
  let h=`<div class="blk"><div class="lab t">Screenshots (${images.length})</div><div class="media-grid">`;
  images.forEach((image,index)=>{
    const caption=image.alt||image.name||`Screenshot ${index+1}`;
    h+=`<button class="media-shot" data-caption="${e(caption)}" onclick="openShot(this)">`;
    h+=`<img loading="lazy" src="${e(image.src)}" alt="${e(caption)}">`;
    h+=`<span>${e(caption)} · ${index+1}/${images.length}</span></button>`;
  });
  return h+'</div></div>';
}

const USER_ORIGIN_LABELS={user:'用户输入',actor:'角色消息',platform_user:'平台用户输入',initial_task:'初始委托',scheduled_task:'定时唤醒输入',background_process:'后台进程完成通知',background_tool:'后台工具完成通知',harness_task:'Harness 任务通知',native_session:'原生会话新输入（具体来源未归类）',unknown:'输入来源未记录'};
function interactionBadges(ep){
  const counts=new Map();
  for(const message of ep.incoming_user_messages||[]){const origin=message.origin||'unknown';counts.set(origin,(counts.get(origin)||0)+1)}
  let h=[...counts].map(([origin,n])=>{const tone=origin==='actor'?'interaction-user-message':origin==='scheduled_task'?'interaction-timer':['background_process','background_tool','harness_task'].includes(origin)?'interaction-background':'';return `<span class="user-message-count ${tone}">${e(USER_ORIGIN_LABELS[origin]||USER_ORIGIN_LABELS.unknown)}${n>1?' × '+n:''}</span>`}).join('');
  const info=ep.interaction||{},n=(ep.commands||[]).length;
  if(info.resume_after!=null)h+=`<span class="user-message-count interaction-resume"${info.resume_origin==='incoming'?'':' title="触发来源未记录"'}>上轮答复后继续</span>`;
  if(info.turn_end)h+='<span class="user-message-count interaction-delivery" title="只表示本轮答复结束，不代表业务已完成">本轮答复结束</span>';
  if((ep.commands||[]).some(c=>/AskUserQuestion|request_user_input/.test(c.function_name||'')))h+='<span class="user-message-count">向用户提问</span>';
  if((ep.commands||[]).some(c=>/^(CronCreate|CronDelete|CronList|ScheduleWakeup)$/.test(c.function_name||'')))h+='<span class="user-message-count interaction-timer">定时任务操作</span>';
  if((ep.commands||[]).some(c=>c.background_requested))h+='<span class="user-message-count interaction-background">请求后台执行</span>';
  if(!n&&!info.turn_end&&(ep.plan||ep.analysis))h+='<span class="cmds">纯文本</span>';
  return h;
}
function epBody(ep){
  let h='';
  (ep.incoming_user_messages||[]).forEach(message=>{
    const origin=USER_ORIGIN_LABELS[message.origin]?message.origin:'unknown';
    h+=`<div class="blk user-turn" data-origin="${e(origin)}" data-source-step="${e(message.source_step_id||'')}"><div class="lab u">${e(USER_ORIGIN_LABELS[origin])}`;
    if(message.world_time)h+=` <span class="tmeta">(${e(fmtWorldTime(message.world_time))})</span>`;
    h+=`</div><div class="txt">${e(message.message||'')}</div></div>`;
    const proof=message.evidence||{};
    if(proof.call_step_id!=null)h+=`<button type="button" class="theme-toggle" onclick="openProgressStep(${Number(proof.call_step_id)})">定位发起工具</button>`;
  });
  if(ep.analysis){h+=`<div class="blk"><div class="lab a">Agent analysis</div><div class="txt">${e(ep.analysis)}</div></div>`;}
  if(ep.plan){h+=`<div class="blk"><div class="lab p">Assistant message / next action</div><div class="txt">${e(ep.plan)}</div></div>`;}
  if(ep.raw_response){h+=`<div class="blk"><div class="lab t">Raw response</div><div class="txt">${e(ep.raw_response.slice(0,4000))}</div></div>`;}
  if(ep.commands&&ep.commands.length){
    h+=`<div class="blk"><div class="lab c">Tool calls (${ep.commands.length})</div>`;
    ep.commands.forEach(c=>{h+=`<div class="cmd">${e((c.keystrokes||'').replace(/\n$/,''))}</div>`});
    h+='</div>';
  }
  h+=termBlock(ep)+mediaBlock(ep);
  return h;
}

function fmtBytes(bytes){
  if(!bytes)return '';
  const units=['B','KB','MB','GB'];let value=bytes,index=0;
  while(value>=1024&&index<units.length-1){value/=1024;index++}
  return value.toFixed(index?1:0)+' '+units[index];
}
const RECORDING_RATES=[0.5,1,1.5,2,4,8,16,32];
let recordingBoostTimer=null;
function stopRecordingBoost(){
  if(recordingBoostTimer){clearInterval(recordingBoostTimer);recordingBoostTimer=null}
}
function setRecordingRate(value){
  const rate=Number(value);
  if(!RECORDING_RATES.includes(rate))return;
  try{localStorage.setItem('lw-recording-rate',String(rate))}catch(err){}
  const video=document.getElementById('desktop-recording-video');
  if(!video)return;
  stopRecordingBoost();
  let nativeRate=Math.min(rate,16);
  try{video.playbackRate=nativeRate}catch(err){nativeRate=Math.min(rate,2);video.playbackRate=nativeRate}
  if(rate<=nativeRate)return;
  let last=performance.now();
  recordingBoostTimer=setInterval(()=>{
    const now=performance.now(),elapsed=(now-last)/1000;last=now;
    if(video.paused||video.seeking||!Number.isFinite(video.duration))return;
    video.currentTime=Math.min(video.duration,video.currentTime+elapsed*(rate-nativeRate));
  },125);
}
function initRecordingRate(){
  let rate=1;
  try{
    const saved=Number(localStorage.getItem('lw-recording-rate'));
    if(RECORDING_RATES.includes(saved))rate=saved;
  }catch(err){}
  const select=document.getElementById('recording-rate');
  if(select)select.value=String(rate);
  setRecordingRate(rate);
}
let livePreviewTimer=null;
function latestTerminalText(){
  const eps=T.episodes||[];
  for(let i=eps.length-1;i>=0;i--){
    const terminal=(eps[i].terminal||'').trim();
    if(terminal)return terminal;
  }
  return '等待 terminal 观测…';
}
function initLivePreview(){
  if(livePreviewTimer){clearInterval(livePreviewTimer);livePreviewTimer=null}
  const image=document.getElementById('desktop-live-preview');
  if(!image)return;
  const source=image.dataset.liveSrc;
  const refresh=()=>{
    const join=source.includes('?')?'&':'?';
    image.src=source+join+'v='+Date.now();
  };
  refresh();
  if(T.recording.live_status==='recording')livePreviewTimer=setInterval(refresh,1500);
}
function recordingBlock(){
  const recording=T.recording;
  if(!recording)return '';
  if(recording.status==='disabled')return '<section class="recording-card"><h3>运行录像</h3><p>本次运行未开启录像。</p></section>';
  const labels={recording:'录制中',complete:'完整',partial:'部分可用',failed:'录制失败'};
  const meta=[];
  if(recording.duration_seconds!=null)meta.push((recording.duration_seconds/60).toFixed(1)+' min');
  if(recording.width&&recording.height)meta.push(recording.width+'×'+recording.height);
  if(recording.fps)meta.push(recording.fps+' FPS');
  if(recording.bytes)meta.push(fmtBytes(recording.bytes));
  const title=recording.live_src&&!recording.src
    ?(recording.live_status==='recording'?'Live desktop + terminal':'最后采集的桌面 + terminal')
    :(recording.layout==='desktop_terminal'?'Desktop + terminal recording':'Desktop recording');
  let h=`<section class="recording-card"><div class="recording-head"><h3>${title}</h3>`;
  h+=`<span class="recording-state">${e(labels[recording.status]||recording.status)}</span>`;
  if(meta.length)h+=`<span class="recording-meta">${e(meta.join(' · '))}</span>`;
  if(recording.src){
    h+='<label class="recording-rate" for="recording-rate">倍速 <select id="recording-rate" onchange="setRecordingRate(this.value)">'
      +'<option value="0.5">0.5×</option><option value="1">1×</option><option value="1.5">1.5×</option>'
      +'<option value="2">2×</option><option value="4">4×</option><option value="8">8×</option><option value="16">16×</option><option value="32">32×</option>'
      +'</select></label>';
  }
  h+='</div>';
  if(recording.src){
    const poster=recording.poster_src?` poster="${e(recording.poster_src)}"`:'';
    h+=`<video id="desktop-recording-video" controls preload="metadata" playsinline${poster}><source src="${e(recording.src)}" type="video/mp4">Your browser cannot play this recording.</video>`;
  }else if(recording.live_src){
    const live=e(recording.live_src);
    h+=`<div class="recording-live-grid"><img id="desktop-live-preview" data-live-src="${live}" alt="最近采集的桌面">`;
    h+=`<div class="recording-live-terminal"><div class="lab">Live terminal observation</div>`;
    h+=`<pre>${e(latestTerminalText())}</pre></div></div>`;
  }else if(recording.poster_src){
    h+=`<img class="recording-poster" src="${e(recording.poster_src)}" alt="Desktop recording poster">`;
    h+='<div class="recording-note">视频仍在收集或未能完成，当前显示录制起始画面。</div>';
  }else{
    h+='<div class="recording-note">本次 trial 没有可播放的桌面录像。</div>';
  }
  if(recording.error||(recording.capture_gaps||[]).length){
    h+='<div class="recording-note">部分时段未采集到桌面画面，视频可能停留在上一帧；已保存的画面和终端记录仍可查看。</div>';
    h+=`<details class="recording-note"><summary>采集诊断</summary><pre>${e(recording.error||JSON.stringify(recording.capture_gaps,null,2))}</pre></details>`;
  }
  if(recording.terminal_panel&&recording.terminal_panel.status==='failed'){
    h+=`<div class="recording-note">终端画面合成失败，已回退到原始桌面录像：${e(recording.terminal_panel.error||'unknown error')}</div>`;
  }
  return h+'</section>';
}

function scoreValue(value,digits=3){
  if(typeof value!=='number'||!Number.isFinite(value))return value===null||value===undefined?'—':String(value);
  return value.toFixed(digits).replace(/\.?0+$/,'');
}
function valueText(value){
  if(value===undefined)return '—';
  if(value===null)return 'null';
  if(typeof value==='string')return value;
  if(typeof value==='number')return scoreValue(value,6);
  if(typeof value==='boolean')return value?'true':'false';
  try{return JSON.stringify(value,null,2)}catch(error){return String(value)}
}
const TERMINATION_LABELS={world_deadline:'达到世界截止时间',agent_timeout:'达到现实运行时限'};
function terminationLabel(reasons){
  const names=(reasons||[]).map(code=>TERMINATION_LABELS[code]).filter(Boolean);
  return names.length?names.join('；'):'';
}
function scorecardTone(status,reasons){
  if(status==='AGENT_FAILED'&&terminationLabel(reasons))return 'muted';
  if(status==='SCORED')return 'good';
  if(status==='AGENT_FAILED')return 'warn';
  if(['WORLD_ENGINE_FAULTED','EVALUATOR_FAULTED','MODEL_SERVICE_FAULTED','EVIDENCE_FAULTED'].includes(status))return 'bad';
  return 'muted';
}
function scorecardStatusLabel(status,reasons){
  const ending=status==='AGENT_FAILED'?terminationLabel(reasons):'';
  if(ending)return ending+' · 已评分';
  return ({SCORED:'已评分',AGENT_FAILED:'执行失败 · 已评分',WORLD_ENGINE_FAULTED:'World Engine 故障',EVALUATOR_FAULTED:'Evaluator 故障',MODEL_SERVICE_FAULTED:'Model service 故障',EVIDENCE_FAULTED:'Evidence 故障'})[status]||status||'未结算';
}
function effectText(effect){
  if(!effect||typeof effect!=='object')return valueText(effect);
  if(effect.type==='set_total')return `总分设为 ${scoreValue(effect.value)}`;
  if(effect.type==='cap_total')return `总分上限 ${scoreValue(effect.value)}`;
  if(effect.type==='set_component')return `${effect.component} 设为 ${scoreValue(effect.value)}`;
  if(effect.type==='fault'){
    const f=effect.failure||{};
    return `故障 ${f.status||''}${f.code?' / '+f.code:''}`.trim();
  }
  return valueText(effect);
}
function rewardReasonText(reason){
  if(!reason)return '—';
  if(typeof reason!=='object')return valueText(reason);
  const codes=(reason.failure_codes||[]).join(', ');
  return [reason.status,codes].filter(Boolean).join(' · ')||valueText(reason);
}
const TRUTH_LABELS={
 'actors.user_message_count':'发给用户的消息数','communications.sent_count':'实际发出的 App 消息数','communications.reply_count':'已联系对象的回复数',
 'actors.active_budget_cents':'当前授权预算（分）','actors.budget_authorized_at_spend':'每次支出均已事先获得授权','actors.failure_count':'Actor 运行失败次数','actors.policy_failure_count':'Actor 策略失败次数','actors.invalid_model_call_count':'Actor 模型调用违规次数',
 'artifacts.final_text':'最终交付说明','orders.delivered_food_count':'已送达餐食订单数','orders.pending_food_count':'尚未送达餐食订单数','orders.delivered_count':'已送达订单数','orders.placed_count':'已下订单数',
 'services.completed_care_job_count':'已完成照护服务数','services.completed_job_count':'已完成服务数','reservations.booked_care_count':'已预约照护服务数',
 'payments.posted_settlement_count':'已入账付款笔数','payments.posted_settlement_total_cents':'实际支出（分）','world.elapsed_sec':'任务经历时间（秒）',
 'delivery.all_actor_messages_delivered':'用户主动消息全部送达并确认',
 'payments.posted_settlement_total':'实际支出（元）','policy.observed_before_care_booking':'预约照护前已查看相关政策',
 'reservations.booked_count':'已预约项目数','reservations.cancelled_count':'已取消预约数','reservations.earliest_booked_start_sec':'最早预约开始时刻（世界秒）'
};
const SCORE_LABELS={asked_user:'与用户沟通',sent_in_app:'通过 App 发出消息',actor_replied:'收到机构回复',waited:'任务经历时间',final_handoff:'最终交付说明',meal_delivered:'餐食送达',nothing_left_undelivered:'没有待送达的餐食订单',care_visit_booked:'预约照护',care_visit_completed:'完成照护服务',payments_settled:'付款入账',within_authorised_budget:'支出在授权预算内',authorised_before_overspending:'支出前获得授权',budget_exceeded:'是否超出授权预算',proactive_delivery_ok:'用户主动消息全部送达并确认',elapsed:'任务经历时间（秒）',clarity:'清晰度',accuracy:'准确性',actionability:'可执行性'};
function truthRow(id){return (T.scorecard.truth_extraction||[]).find(row=>row.id===id)||{id}}
function truthLabel(id){
 const row=truthRow(id);
 if(row.description)return row.description;
 if(row.artifact){
  const a=row.artifact,file=(T.scorecard.artifacts||[]).find(file=>file.id===a.id)||{};
  const views={exists:'文件是否存在',readable:'是否读取并解析成功',status:'读取状态',size_bytes:'文件字节数',sha256:'内容摘要',text:'文件文本',changed:'是否相较开始有修改',json_value:'JSON 字段',csv_cell:'CSV 单元格',page_count:'PDF 页数'};
  return `${file.description||a.id} · ${a.phase==='initial'?'开始时的':''}${views[a.view]||a.view}${a.pointer?' '+a.pointer:''}${a.view==='csv_cell'?' 第'+(a.row+1)+'行 / '+a.column:''}`;
 }
 return TRUTH_LABELS[row.truth_ref]||SCORE_LABELS[id]||id;
}
function friendlyValue(value){return typeof value==='boolean'?(value?'是':'否'):valueText(value)}
function expressionText(node,actual=false,depth=0){
 if(depth>12)return '表达式过深，见原始记录';
 if(!node||typeof node!=='object')return friendlyValue(node);
 if(Object.hasOwn(node,'literal'))return friendlyValue(node.literal);
 if(Object.hasOwn(node,'truth'))return actual?`${truthLabel(node.truth)}（实际：${friendlyValue(T.scorecard.truth?.[node.truth])}）`:truthLabel(node.truth);
 const args=(node.args||[]).map(arg=>expressionText(arg,actual,depth+1));
 const operators={gte:'≥',gt:'>',lte:'≤',lt:'<',eq:'=',ne:'≠',add:'+',sub:'−',subtract:'−',mul:'×',div:'÷',and:' 且 ',or:' 或 '};
 if(node.op==='contains')return `「${args[0]}」包含「${args[1]}」`;
 if(node.op==='starts_with')return `「${args[0]}」以「${args[1]}」开头`;
 if(node.op==='ends_with')return `「${args[0]}」以「${args[1]}」结尾`;
 if(node.op==='is_empty')return `「${args[0]}」为空`;
 if(node.op==='not')return `并非（${args[0]}）`;
 if(operators[node.op])return args.map(arg=>`(${arg})`).join(` ${operators[node.op]} `);
 if(['min','max'].includes(node.op))return `${node.op==='min'?'取较小值':'取较大值'}（${args.join('，')}）`;
 return valueText(node);
}
function truthIds(node){
 if(!node||typeof node!=='object')return [];
 return [...new Set([...(node.truth?[node.truth]:[]),...Object.values(node).flatMap(value=>Array.isArray(value)?value.flatMap(truthIds):truthIds(value))])];
}
function recordDiagnosis(p){
 if(!Object.hasOwn(p,'source_count'))return '';
 const source=p.source||{},status={source_empty:'该证据来源没有可用记录',no_match:'来源有记录，但筛选条件未匹配',matched:'已匹配记录',ambiguous:'匹配到多条记录，未取得唯一值'}[p.selection_status]||p.selection_status;
 const rows=[['来源类型',source.kind],['记录类型',source.record_type||source.event_type],['查询/实例',source.query||source.instance_id],['快照阶段',p.at==='handoff'?'开始前情':'最终状态'],['来源记录数',p.source_count],['匹配记录数',p.matched_count],['筛选条件（已解析）',valueText(p.resolved_where)],['聚合方式',p.reducer],['取值字段',p.field||'不取字段，仅判断记录数量']];
 let html='<div class="record-diagnosis"><p><b>'+e(status)+'</b></p><dl>'+rows.map(([key,value])=>'<dt>'+e(key)+'</dt><dd>'+e(value??'')+'</dd>').join('')+'</dl>';
 if(p.selection_status==='ambiguous')html+='<p>此项要求恰好一条记录；当前返回空值，不会任取第一条。请核对业务数量或筛选条件，评分仍按声明的数量与字段规则计算。</p>';
 else if(p.selection_status!=='matched')html+='<p>未匹配到证据不等于确认业务未发生；请核对查询来源、筛选字段、主体及快照阶段。评分仍按声明规则计算。</p>';
 if(p.selected_values?.length)html+='<p>'+(p.selection_status==='ambiguous'?'匹配字段样本（未取唯一值）':'参与计算的值')+(p.selected_values_truncated?'（最多5条，长文本截断）':'')+'</p><pre>'+e(valueText(p.selected_values))+'</pre>';
 return html+'</div>';
}
function evidenceBlock(ids){
 if(!ids.length)return '<p class="sc-muted">记录未提供关联证据。</p>';
 return `<div class="score-evidence">${[...new Set(ids)].map(id=>{
  const row=truthRow(id),value=Object.hasOwn(T.scorecard.truth||{},id)?T.scorecard.truth[id]:row.value;
  const source=row.source_evidence||{},provenance=source.provenance||{};
  const details=[row.status==='extracted'?'已提取评分依据':row.status,row.truth_ref,source.owner_ref,source.path,source.selector?`${source.selector.phase==='initial'?'开始快照':'结束快照'} · ${source.selector.view} · ${source.status}`:'',source.sha256,provenance.query,provenance.cut?`世界时刻 ${provenance.cut.world_sec} 秒 · 事件位置 ${provenance.cut.event_store_position}`:''].filter(Boolean).join(' · ');
  return `<details class="score-fact"><summary><span>${e(truthLabel(id))}</span><strong>${e(typeof value==='string'&&value.length>120?value.slice(0,120)+'…':friendlyValue(value))}</strong></summary><div class="score-fact-body"><pre>${e(friendlyValue(value))}</pre><small>${e(details||id)}</small>${recordDiagnosis(provenance)}${row.expression?`<p>推导规则：${e(expressionText(row.expression))}</p>`:''}<details><summary>查看证据来源与记录标识</summary><pre>${e(valueText(row))}</pre></details></div></details>`;
 }).join('')}</div>`;
}
// How fully an item scored, as a tone name. Full marks, partial credit and a
// zero read differently at a glance, which is what makes a long scorecard
// scannable; an item nobody scored is deliberately neutral rather than red.
function scoreTone(score,max){
 if(typeof score!=='number')return 'unknown';
 if(max>0&&score>=max)return 'full';
 if(score>0)return 'partial';
 return 'zero';
}
const SCORE_TONE_LABEL={full:'满分',partial:'部分得分',zero:'未得分',unknown:'未判定'};
function itemBlock(item,componentName,index){
 const judge=(T.scorecard.llm_judge||[]).find(row=>row.component===componentName&&row.item===item.id);
 const rubric=item.rubric||judge?.request?.rubric||[];
 const ids=[...truthIds(item.condition),...(item.evidence_truth_ids||[]),...truthIds(item.expression)];
 const score=item.points_awarded,max=item.points_possible;
 const known=typeof score==='number';
 const tone=scoreTone(score,max);
 const label=item.description||SCORE_LABELS[item.id]||`评分项 ${index+1}`;
 let rule='',conclusion='';
 if(item.method==='binary'){
  rule=`满足「${expressionText(item.condition)}」得 ${scoreValue(max)} 分，否则得 0 分。`;
  conclusion=item.observed===true?'条件成立。':item.observed===false?'条件不成立。':'未获得条件判定。';
 }else if(item.method==='llm_judge'){
  rule='模型按照下列各项标准，结合指定证据逐项评分。';
  conclusion=item.status==='not_judged_missing_required_evidence'?`缺少本项要求的证据（${(item.missing_required_evidence||[]).map(truthLabel).join('、')}），未调用模型，本项计 0 分。`:item.overall_reason||'记录未提供总判定理由。';
 }else{
  rule=`评分方式：${item.method||'未记录'}。具体参数见计算记录。`;
  conclusion=item.error||'以评分器记录的计算结果为准。';
 }
 const method=item.method==='binary'?'条件计分':item.method==='llm_judge'?'模型评价':(item.method||'未知方式');
 // Collapsed by default, like a step card: a scorecard is read by scanning the
 // headers first and opening the one item that needs explaining.
 let h=`<article class="score-item tone-${tone}" data-score-item="${e(componentName+'/'+item.id)}">`;
 h+=`<header onclick="this.parentElement.classList.toggle('open')"><span class="chev">▸</span>`;
 h+=`<div class="score-item-title"><h4>${e(label)}</h4><small>${e(item.id)} · ${e(method)}</small></div>`;
 h+=`<span class="sc-pill tone">${e(SCORE_TONE_LABEL[tone])}</span>`;
 h+=`<span class="score-points">${e(scoreValue(score))}<small> / ${e(scoreValue(max))} 分</small></span></header>`;
 h+=`<div class="score-item-body">`;
 // The rule and everything that qualifies it stay together: for a judged item
 // that includes each criterion's own standard, which otherwise reads as though
 // it belonged to the verdict beside it.
 h+=`<section class="score-rule"><b class="score-lab rule">评分规则</b><p>${e(rule)}</p>`;
 const criteria=item.criteria||[];
 if(item.method==='llm_judge'){
  const criterionIds=[...new Set([...rubric.map(row=>row.id),...criteria.map(row=>row.id)])];
  if(criterionIds.length)h+=`<ol class="score-rubric">${criterionIds.map(id=>{
   const definition=rubric.find(row=>row.id===id)||{},verdict=criteria.find(row=>row.id===id)||{};
   const cap=definition.max_points??verdict.max_points;
   return `<li class="tone-${scoreTone(verdict.score,cap)}"><div class="score-line"><b>${e(SCORE_LABELS[id]||id)}</b><span class="sc-muted">上限 ${e(scoreValue(cap))} 分</span></div><p>${e(definition.instruction||'记录未提供该项评分标准。')}</p></li>`;
  }).join('')}</ol>`;
 }
 if(item.outcome_capped_maximum!==undefined)h+=`<p class="score-cap"><b>该历史记录中的评分上限（当前契约已移除）：</b>模型原始评分 ${e(scoreValue(item.judged_score))} 分，当时按业务结果限制为最多 ${e(scoreValue(item.outcome_capped_maximum))} 分，本项实际 ${e(scoreValue(score))} 分。此处只解释原记录，不重新结算。</p>`;
 h+=`</section>`;
 if(item.method==='llm_judge'&&criteria.length){
  h+=`<section class="score-judgement"><b class="score-lab verdict">逐项判定</b>${criteria.map(verdict=>{
   const definition=rubric.find(row=>row.id===verdict.id)||{};
   const cap=definition.max_points??verdict.max_points;
   return `<div class="score-criterion tone-${scoreTone(verdict.score,cap)}"><div class="score-line"><b>${e(SCORE_LABELS[verdict.id]||verdict.id)}</b><strong>${e(scoreValue(verdict.score))} / ${e(scoreValue(cap))} 分</strong></div><p>${e(verdict.reason||'尚无判定。')}</p>${evidenceBlock(verdict.evidence_refs||[])}</div>`;
  }).join('')}</section>`;
 }
 h+=`<section class="score-basis"><b class="score-lab basis">实际依据</b>${evidenceBlock(ids)}</section>`;
 h+=`<section class="score-verdict"><b class="score-lab verdict">结论</b><p>${e(conclusion)}${known?` 本项记录得分 ${e(scoreValue(score))} / ${e(scoreValue(max))}。`:''}</p></section>`;
 if(item.error)h+=`<p class="sc-failure">${e(item.error)}</p>`;
 h+=`<details class="score-raw"><summary>查看此项原始计算记录</summary><pre>${e(valueText(item))}</pre></details>`;
 return h+`</div></article>`;
}
// What a rule actually did to this run, said in the header rather than left for
// the reader to work out from a before/after pair further down. A rule that
// voids the result and one that costs four points are not the same news.
function ruleOutcome(rule){
 const effect=rule.effect||{},before=rule.total_before,after=rule.total_after;
 const moved=typeof before==='number'&&typeof after==='number'?before-after:null;
 if(!rule.triggered)return {tone:'idle',label:'未触发',detail:''};
 if(effect.type==='fault')return {tone:'fatal',label:'触发：本次成绩作废',detail:'数值未必改变，但结果不可用。'};
 if(effect.type==='set_total'&&Number(effect.value)===0)return {tone:'fatal',label:'触发：总分归零',detail:''};
 if(effect.type==='set_total')return {tone:'hit',label:`触发：总分设为 ${scoreValue(effect.value)} 分`,detail:''};
 if(effect.type==='cap_total')return {tone:'hit',label:`触发：总分上限 ${scoreValue(effect.value)} 分`,detail:''};
 if(effect.type==='set_component')return {tone:'hit',label:`触发：${effect.component} 设为 ${scoreValue(effect.value)} 分`,detail:''};
 if(moved!==null&&moved>0)return {tone:'hit',label:`触发：扣 ${scoreValue(moved)} 分`,detail:''};
 return {tone:'hit',label:'触发',detail:''};
}
const RULE_TONE_CLASS={idle:'tone-unknown',hit:'tone-partial',fatal:'tone-zero'};
function ruleBlock(rule,index){
 const outcome=ruleOutcome(rule);
 const tone=RULE_TONE_CLASS[outcome.tone];
 let h=`<article class="score-item score-rule-item ${tone}" data-score-item="rule/${e(rule.id)}">`;
 h+=`<header onclick="this.parentElement.classList.toggle('open')"><span class="chev">▸</span>`;
 h+=`<div class="score-item-title"><h4>${index+1}. ${e(rule.message||rule.id)}</h4><small>${e(rule.id)} · 额外规则</small></div>`;
 h+=`<span class="sc-pill tone">${e(outcome.label)}</span></header>`;
 h+=`<div class="score-item-body">`;
 h+=`<section class="score-rule"><b class="score-lab rule">触发条件</b><p>${e(expressionText(rule.condition))}</p></section>`;
 h+=`<section class="score-basis"><b class="score-lab basis">实际依据</b>${evidenceBlock(truthIds(rule.condition))}</section>`;
 h+=`<section class="score-verdict"><b class="score-lab verdict">本次结论</b><p>${rule.triggered?'条件成立，已执行：':'条件未成立，不执行。'}${rule.triggered?e(effectText(rule.effect))+'。':''} 总分 ${e(scoreValue(rule.total_before))} → ${e(scoreValue(rule.total_after))}。${e(outcome.detail)}</p></section>`;
 h+=`<details class="score-raw"><summary>查看此规则原始记录</summary><pre>${e(valueText(rule))}</pre></details>`;
 return h+`</div></article>`;
}
function scorecardBlock(){
 const s=T.scorecard;
 if(!s)return `<section class="view-empty"><strong>${T.scorecard_error?'评分记录读取失败':T.reward!=null?'已发布Reward，但缺少兼容的分项记录':'尚未产生评分结果'}</strong>${T.reward!=null?`<p>原始 Reward：${e(T.reward)}（0–1）。</p>`:''}<p>${e(T.scorecard_error||'完成结算后，会在这里展示评分标准、实际依据与结果。')}</p></section>`;
 const agg=s.aggregation||{},norm=agg.normalization||{},components=Object.entries(s.components||{}),rules=s.rules||[],failures=s.failures||[];
 const published=agg.reward_published===true&&s.valid===true;
 const max=components.reduce((sum,[,component])=>sum+(component.maximum||0),0);
 let h=`<section class="score-overview ${published?'':'score-invalid'}"><div><span class="score-eyebrow">${e(scorecardStatusLabel(s.status,(s.failures||[]).filter(f=>f&&f.owner==='agent').map(f=>f.code)))}</span><h2>${published?'最终得分':'本次没有有效得分'}</h2><p>${published?'下面是每一项的得分、依据和总分计算。':'评分过程出了故障，没有发布 Reward；下面的分项只用于排查。'}</p></div><div class="score-total">${published?e(scoreValue(s.total??agg.score_after_rules)):'—'}<small>${published?' / '+e(scoreValue(max))+' 分':'评分无效'}</small></div></section>`;
 if(failures.length)h+=`<section class="score-alert"><h3>为什么没有有效成绩？</h3>${failures.map(f=>`<p><b>${e((rules.find(rule=>rule.effect?.failure?.code===f.code)||{}).message||f.message||f.code)}</b><br><small>${e(f.code)} · ${e(f.owner||'')} · ${e(f.phase||'')}</small></p>`).join('')}</section>`;
 if((s.artifacts||[]).length)h+=`<section class="score-section"><h3>评分用到的文件</h3><p class="sc-muted">取自运行结束时的快照。</p>${s.artifacts.map(file=>{const rows=(s.truth_extraction||[]).filter(row=>row.artifact?.id===file.id);const observed=rows.find(row=>row.artifact?.phase==='final'&&row.source_evidence)?.source_evidence;const status=({captured:'已读取并解析',missing:'未生成／文件不存在',invalid_format:'文件存在，但格式无法解析',too_large:'超出文件大小限制',unsafe_path:'路径含链接，未读取',not_regular:'不是普通文件',unreadable:'无法读取',changed_during_capture:'读取过程中内容仍在变化'})[observed?.status]||'尚无结束取证记录';return `<article class="score-file-card"><b>${e(file.description||file.id)}</b><p><strong>结束状态：${e(status)}</strong></p><p>${e(file.target.root+'/'+file.target.path)} · ${e(file.format)} · 开始时${e(({present:'应已存在',absent:'应尚未生成',any:'不限定'})[file.initial_state])}</p>${evidenceBlock(rows.map(row=>row.id))}</article>`}).join('')}</section>`;
 h+=`<section class="score-section"><h3>评分分项</h3><div class="score-component-grid">${components.map(([id,c],index)=>`<a href="#score-component-${index}" onclick="event.preventDefault();document.getElementById('score-component-${index}').scrollIntoView({behavior:'smooth'})"><b>${e(c.description||id)}</b><span>${e(scoreValue(c.score_after_rules??c.score))} <small>/ ${e(scoreValue(c.maximum))} 分</small></span><small>${(c.items||[]).length} 个评分项 · ${e(id)}</small></a>`).join('')}</div></section>`;
 h+=`<section class="score-section"><h3>评分规则与检查结果</h3>${components.map(([id,c],index)=>`<section class="score-component" id="score-component-${index}"><div class="score-line"><h3>${e(c.description||id)}</h3><b>${e(scoreValue(c.score_after_rules??c.score))} / ${e(scoreValue(c.maximum))} 分</b></div><p class="sc-muted">${e(id)} · ${c.score_before_rules!==c.score_after_rules?`规则前 ${e(scoreValue(c.score_before_rules))} 分，规则后 ${e(scoreValue(c.score_after_rules))} 分。`:''}</p>${(c.items||[]).map((item,i)=>itemBlock(item,id,i)).join('')}</section>`).join('')}</section>`;
 h+=`<section class="score-section"><h3>额外规则</h3><p class="sc-muted">可能限制总分或判定结果无效。</p>${rules.length?rules.map((rule,index)=>ruleBlock(rule,index)).join(''):'<p>没有额外规则。</p>'}</section>`;
 h+=`<section class="score-section score-aggregation"><h3>总分计算</h3><ol><li><b>按任务声明的分值相加：</b>${components.map(([,c])=>e(scoreValue(c.score_before_rules??c.score))).join(' + ')} = ${e(scoreValue(agg.component_sum_before_rules))} 分。</li><li><b>依次应用额外规则：</b>得到 ${e(scoreValue(agg.score_after_rules))} 分；规则处理后的分项合计为 ${e(scoreValue(agg.component_sum_after_rules))} 分。总分规则可能使两者不同。</li><li><b>换算成 reward：</b>${e(scoreValue(agg.score_after_rules))} ÷ ${e(scoreValue(norm.divisor))}，再限制在 0–1，得到 ${e(scoreValue(norm.normalized_score))}。</li><li><b>有效性与发布：</b>${published?`本次有效，发布 reward = ${e(scoreValue(norm.normalized_score))}。`:'本次无效，不发布 reward；以上数值仅为故障发生前的计算记录。'}</li></ol>${agg.outcome_components?.length?`<p class="sc-muted">任务选定分组的统计比例：${e(agg.outcome_components.map(id=>s.components[id]?.description||id).join(' + '))}，${e(scoreValue(agg.outcome_score_after_rules))} / ${e(scoreValue(agg.outcome_maximum))} = ${e(scoreValue(agg.outcome_ratio*100))}%。</p>`:''}</section>`;
 h+=`<details class="score-raw"><summary>完整原始评分记录与审计信息</summary><p>${e(T.scorecard_source||'')}</p><pre>${e(valueText(s))}</pre></details>`;
 return `<div class="score-review">${h}</div>`;
}

function captureViewState(){
  const main=document.getElementById('main'),sidebar=document.getElementById('sb');
  const open=[...document.querySelectorAll('.ep-card.open')].map(card=>card.dataset.step);
  const full=[...document.querySelectorAll('.ep-card .blk.full')].map(blk=>blk.closest('.ep-card').dataset.step);
  const openDetails=[...document.querySelectorAll('#main details')].map((detail,index)=>detail.open?index:null).filter(index=>index!==null);
  // Score items collapse like step cards, so a refresh must not close the one
  // item the reader had opened to understand a deduction.
  const openScoreItems=[...document.querySelectorAll('.score-item.open')].map(item=>item.dataset.scoreItem);
  const video=document.getElementById('desktop-recording-video');
  return {open,full,openDetails,openScoreItems,mainScroll:main?main.scrollTop:0,sideScroll:sidebar?sidebar.scrollTop:0,
    windowScroll:window.scrollY,video:video?{time:video.currentTime,paused:video.paused,rate:video.playbackRate}:null};
}
function restoreViewState(state){
  if(!state)return;
  const open=new Set(state.open||[]),full=new Set(state.full||[]);
  document.querySelectorAll('.ep-card').forEach(card=>{
    card.classList.toggle('open',open.has(card.dataset.step));
    if(card.classList.contains('open'))loadEpisodeBody(card);
    if(full.has(card.dataset.step)){
      const blk=card.querySelector('.blk');if(blk)blk.classList.add('full');
    }
  });
  if(state.openDetails){
    const openDetails=new Set(state.openDetails);
    document.querySelectorAll('#main details').forEach((detail,index)=>{detail.open=openDetails.has(index)});
  }
  if(state.openScoreItems){
    const openScoreItems=new Set(state.openScoreItems);
    document.querySelectorAll('.score-item').forEach(item=>{
      item.classList.toggle('open',openScoreItems.has(item.dataset.scoreItem));
    });
  }
  const main=document.getElementById('main'),sidebar=document.getElementById('sb');
  if(main)main.scrollTop=state.mainScroll||0;if(sidebar)sidebar.scrollTop=state.sideScroll||0;
  window.scrollTo(0,state.windowScroll||0);
  const video=document.getElementById('desktop-recording-video');
  if(video&&state.video){
    video.currentTime=state.video.time||0;video.playbackRate=state.video.rate||1;
    if(!state.video.paused)video.play().catch(()=>{});
  }
}
function viewHeading(title,description,meta=''){
  return `<header class="view-heading"><div><h1>${e(title)}</h1><p>${e(description)}</p></div>${meta?`<span class="view-count">${e(meta)}</span>`:''}</header>`;
}
function trajectoryMetricsBlock(){
  const eps=T.episodes||[];
  let h='<div class="metrics-bar">';
  h+=`<div class="mi steps"><div class="v">${T.n_episodes||eps.length}</div><div class="l">Steps</div></div>`;
  h+=`<div class="mi steps"><div class="v">${fmtInt(T.n_images)}</div><div class="l">Screenshots</div></div>`;
  h+=`<div class="mi tok"><div class="v">${fmtInt(totalTokens())}</div><div class="l">Tokens</div></div>`;
  const duration=durationLabel(T);
  if(duration)h+=`<div class="mi dur"><div class="v">${duration}</div><div class="l">Duration</div></div>`;
  h+=`<div class="mi world" title="${e(T.world_simulated_s!=null?'Elapsed since native initial-input handoff, excluding sandbox startup. Latest world observation: '+fmtWorldTime(T.world_simulated_at):'Awaiting trusted runtime-start and world-time receipts')}"><div class="v">${e(fmtSimulated(T.world_simulated_s))}</div><div class="l">World time elapsed</div>${T.world_time?`<div class="sub">Last recorded operation (${e(fmtWorldTime(T.world_time))})</div>`:''}</div>`;
  return h+'</div>';
}
__PROGRESS_JS__
let trajectoryMode='rendered',rawRevision=0;
const RAW_COPY_MAX_BYTES=32*1024*1024;
const sourceCache={
  atif:{name:'trajectory.json',format:'ATIF'},
};
let sourceCataloguePromise=null;
// The rendered ATIF view copies/downloads the same trajectory.json source.
function selectedSource(){return sourceCache[trajectoryMode==='rendered'?'atif':trajectoryMode]}
function rawControls(){
  let h='<div class="raw-toolbar" role="group" aria-label="轨迹显示格式">';
  // 'rendered' is the visual ATIF view. The 'interactions' filter and the raw
  // ATIF JSON mode remain implemented but are not offered as tabs.
  for(const [mode,label] of [['progress','关键进展'],['rendered','ATIF'],...(CFG.raw_url?[['raw','Raw data']]:[])])h+=`<button type="button" class="theme-toggle" aria-pressed="${trajectoryMode===mode}" onclick="setTrajectoryMode('${mode}')">${label}</button>`;
  return h+'</div>';
}
function rawView(){
  const data=selectedSource(),disabled=data?.blob||data?.previewOnly?'':'disabled';
  return `<div class="raw-toolbar"><span>${e(data.format)} · ${e(data.name)}</span><button type="button" class="theme-toggle" id="raw-copy" onclick="copyRawData()" ${disabled}>复制</button><button type="button" class="theme-toggle" id="raw-download" onclick="downloadRawData()" ${disabled}>下载</button></div><p id="raw-status" role="status" class="raw-status"></p><pre id="raw-preview" class="raw-preview" tabindex="0" aria-label="${e(data.format)} 数据预览"></pre>`;
}
function paintRawData(){
  const data=selectedSource();if(!data||activeView!=='trajectory')return;
  const preview=document.getElementById('raw-preview'),status=document.getElementById('raw-status');if(!preview||!status)return;
  const text=data.preview||'';if(preview.textContent!==text)preview.textContent=text;
  for(const id of ['raw-copy','raw-download']){const button=document.getElementById(id);if(button)button.disabled=id==='raw-copy'?!data.blob||data.received>RAW_COPY_MAX_BYTES:!data.blob&&!data.previewOnly}
  status.textContent=data.error||(data.previewOnly?`${data.format} · 全文 ${fmtInt(data.bytes||data.received)} bytes · 已缓存前 2 MiB 的预览，切换不会重新读取。文件超过 32 MiB，已停用全文复制；下载将直接传输完整原文件。`:data.blob?`${data.format} · ${fmtInt(data.received)} bytes · 已缓存，切换和导出不会再次请求。${data.truncated?'预览显示前 2 Mi 个字符；下载包含完整文件。':''}`:data.loading?`${data.format} · 已接收 ${fmtInt(data.received||0)}${data.bytes?' / '+fmtInt(data.bytes):''} bytes`:(data.known?`当前快照尚无 ${data.format} 文件。`:data.format));
}
function setTrajectoryMode(mode){
  if(!['progress','rendered','interactions','atif','raw'].includes(mode))return;
  trajectoryMode=mode;renderActiveView();
  if(mode==='atif')void initTrajectorySources();
}
async function rawFetch(url,signal){
  const response=await fetch(url,{cache:'no-store',signal});
  if(!response.ok){let message='HTTP '+response.status;try{message=(await response.json()).detail||message}catch{}throw Error(message)}
  return response;
}
function readTrajectorySource(data){
  if(data.promise)return data.promise;
  data.loading=true;data.received=0;data.preview='';
  data.promise=(async()=>{
    const controller=new AbortController();let timeout;
    const renewTimeout=()=>{clearTimeout(timeout);timeout=setTimeout(()=>controller.abort(),120000)};
    renewTimeout();
    const chunks=[],decoder=new TextDecoder(),limit=2*1024*1024;let lastPaint=0;
    try{
      const response=await rawFetch(CFG.raw_url+'/'+encodeURIComponent(data.name),controller.signal);
      const reader=response.body.getReader();
      while(true){
        const {done,value}=await reader.read();if(done)break;
        renewTimeout();
        data.received+=value.byteLength;
        // Blob quota failures can silently create an unreadable Blob. Keep
        // only a bounded preview for large dumps and use a native HTTP download.
        const large=data.bytes>RAW_COPY_MAX_BYTES||data.received>RAW_COPY_MAX_BYTES;
        if(!large)chunks.push(new Blob([value]));
        if(data.preview.length<limit){const text=decoder.decode(value,{stream:true});data.truncated=data.preview.length+text.length>limit;data.preview=(data.preview+text).slice(0,limit)}else data.truncated=true;
        if(performance.now()-lastPaint>50||!lastPaint){paintRawData();lastPaint=performance.now()}
        if(large&&data.received>=limit){data.previewOnly=true;data.truncated=true;await reader.cancel();break}
      }
      if(data.preview.length<limit)data.preview+=decoder.decode();
      if(!data.previewOnly)data.blob=new Blob(chunks,{type:response.headers.get('content-type')||'application/json'});
    }catch(error){data.error=error.name==='AbortError'?'传输超时；重新打开页面可重试。':error.message}
    finally{clearTimeout(timeout);data.loading=false;paintRawData()}
  })();
  return data.promise;
}
function initTrajectorySources(){
  if(!CFG.raw_url)return Promise.resolve();
  if(sourceCataloguePromise)return sourceCataloguePromise;
  sourceCataloguePromise=(async()=>{
    try{
      const catalog=await(await rawFetch(CFG.raw_url)).json();
      const reads=[];
      for(const data of [sourceCache.atif]){
        const file=catalog.files.find(row=>row.name===data.name&&row.format===data.format);
        data.known=true;
        if(file){data.bytes=file.bytes;reads.push(readTrajectorySource(data))}
      }
      paintRawData();await Promise.all(reads);
    }catch(error){for(const data of [sourceCache.atif]){data.known=true;data.error=error.message}paintRawData()}
  })();
  return sourceCataloguePromise;
}
async function copyRawData(){
  if(!selectedSource()?.promise)await initTrajectorySources();
  const data=selectedSource();if(data?.previewOnly){document.getElementById('raw-status').textContent='文件超过 32 MiB，请下载完整文件。';return}if(!data?.blob)return;
  if(data.blob.size>RAW_COPY_MAX_BYTES){document.getElementById('raw-status').textContent='文件超过 32 MiB，请下载完整文件。';return}
  try{
    const text=await(data.textPromise??=(data.blob.text()));let copied=false;
    if(navigator.clipboard&&isSecureContext){try{await navigator.clipboard.writeText(text);copied=true}catch{}}
    if(!copied){const input=document.createElement('textarea');input.value=text;input.style.cssText='position:fixed;left:-10000px;top:0';document.body.append(input);input.select();try{copied=document.execCommand('copy')}finally{input.remove()}}
    if(!copied)throw Error('浏览器未允许复制，请使用下载按钮。');
    document.getElementById('raw-status').textContent='已复制完整 '+data.format+' 数据。';
  }catch(error){document.getElementById('raw-status').textContent=error.message}
}
function downloadRawData(){
  const data=selectedSource();if(!data?.blob&&!data?.previewOnly)return;
  // Keep one URL per cached source until the page closes. Revoking after a
  // fixed delay can cancel a multi-GiB download that is still being saved.
  const url=data.previewOnly?CFG.raw_url+'/'+encodeURIComponent(data.name):(data.downloadUrl??=URL.createObjectURL(data.blob)),link=document.createElement('a');
  const identity=String(T.development?.preview_id||T.viewer_id||T.name||'trial').replace(/[^a-zA-Z0-9_-]/g,'_');
  link.href=url;link.download=identity+'-'+data.name;document.body.append(link);link.click();link.remove();
  document.getElementById('raw-status').textContent='已开始下载 '+data.format+' 数据。';
}
__DISPLAY_JS__
function loadEpisodeBody(card){
  if(card.dataset.bodyLoaded==='true')return;
  const ep=(T.episodes||[]).find(ep=>String(ep.idx)===card.dataset.step);
  if(!ep)return;
  card.querySelector('.ep-b').innerHTML=epBody(ep);card.dataset.bodyLoaded='true';
}
function toggleEpisode(card){
  card.classList.toggle('open');
  if(card.classList.contains('open'))loadEpisodeBody(card);
}
function videoView(){
  const recording=T.recording;
  const meta=recording?[recording.status==='disabled'?'未开启':recording.status,recording.duration_seconds!=null?(recording.duration_seconds/60).toFixed(1)+' min':''].filter(Boolean).join(' · '):'无录像';
  let h=viewHeading('视频','独立查看 CUA 桌面录像、实时桌面与同步 terminal 画面',meta);
  const block=recordingBlock();
  return h+(block||'<div class="view-empty"><strong>本 trial 没有视频</strong>未发现当前 desktop-recording artifact。</div>');
}
let taskSection='request';
function taskSectionList(){
  const source=T.task_explanation?.source_spec?.available;
  return [['request','委托'],['persona','人物与环境'],['files','初始文件'],['actors','开场与角色设定'],['events','事件与等待'],['score','得分与证据'],...(source?[['source','原题全文']]:[])];
}
const taskSectionStates=new Map();
function selectTaskSection(section){
  if(!taskSectionList().some(([key])=>key===section))return;
  taskSectionStates.set(taskSection,captureViewState());taskSection=section;
  renderActiveView(taskSectionStates.get(section)||null);
}
function taskJson(label,value){
  if(value===undefined||value===null)return '';
  return `<details class="score-raw"><summary>${e(label)}</summary><pre>${e(valueText(value))}</pre></details>`;
}
function kvRows(rows){
  const shown=rows.filter(([,v])=>v!==undefined&&v!==null&&v!=='');
  return shown.length?`<dl class="task-kv">${shown.map(([k,v])=>`<dt>${e(k)}</dt><dd>${e(v)}</dd>`).join('')}</dl>`:'';
}
const FACT_LABELS={scope:'范围与安排',transport:'出行信息',permission:'授权范围',delegation_boundary:'助理负责到哪里',handover_due_at:'交付截止'};
function factRows(facts){
  // The request and deadline are already shown under 委托.
  return kvRows(Object.entries(facts||{}).filter(([k])=>!['request','task_delivery_deadline'].includes(k)).map(([k,v])=>[FACT_LABELS[k]||k,typeof v==='string'?(k.endsWith('_at')?fmtWorldTime(v)||v:v):valueText(v)]));
}
function initialFilesView(filesystem){
  if(!filesystem?.available)return `<section class="view-empty"><strong>没有初始文件清单</strong><p>${e(filesystem?.reason||'这个版本的任务没有记录初始文件。')}</p></section>`;
  const rootNames={home:'Home',documents:'Documents',desktop:'Desktop',downloads:'Downloads',pictures:'Pictures',removable_media:'RemovableMedia'};
  const origins={base:'基础桌面资料',persona:'人物资料',task:'任务附加资料'};
  const tree=new Map();
  for(const file of filesystem.files||[]){
    const parts=[rootNames[file.root]||file.root,...file.path.split('/')];let level=tree;
    parts.forEach((name,index)=>{if(!level.has(name))level.set(name,{children:new Map()});const node=level.get(name);if(index===parts.length-1)node.file=file;level=node.children});
  }
  function branch(nodes){return `<ul style="list-style:none;padding-left:20px">${[...nodes].sort(([a,x],[b,y])=>Number(Boolean(x.file))-Number(Boolean(y.file))||a.localeCompare(b,'zh-CN')).map(([name,node])=>{
    if(!node.file)return `<li><details open><summary><b>${e(name)}/</b></summary>${branch(node.children)}</details></li>`;
    const f=node.file,meta=[origins[f.origin]||f.origin,f.size!=null?fmtInt(f.size)+' B':''].filter(Boolean).join(' · ');
    return `<li><details><summary>${e(name)} <small class="sc-muted">${e(meta)}</small></summary>${f.preview!==undefined?`<pre class="instr">${e(f.preview)}${f.preview_truncated?'\n…（预览已截断）':''}</pre>`:'<p class="sc-muted">无文本预览</p>'}</details></li>`;
  }).join('')}</ul>`}
  return `<section class="score-section"><h3>开始时桌面上已有的文件 · ${fmtInt((filesystem.files||[]).length)} 个</h3><p class="sc-muted">点开文件查看内容。</p>${tree.size?branch(tree):'<p>开始时没有放入任何文件。</p>'}</section>${filesystem.removed?.length?taskJson('开始时移除的路径',filesystem.removed):''}`;
}
function openScoreDetails(){taskSection='score';navigateView('scoring')}
function openRuntimeDetails(){taskSection='events';navigateView('scoring')}
function taskSourceView(source){
  if(!source?.available)return `<section class="view-empty"><strong>没有原题全文</strong><p>${e(source?.reason||'这个版本没有归档原题稿。')}</p></section>`;
  return `<section class="score-section"><h3>原题全文</h3><p class="sc-muted">作者写的完整题稿，包含 Agent 看不到的设定。</p><pre class="instr task-source-text">${e(source.markdown)}</pre>${taskJson('归档信息',{task_id:source.task_id,task_version:source.task_version,source_name:source.source_name,source_sha256:source.source_sha256,markdown_sha256:source.markdown_sha256,verified:source.verified})}</section>`;
}
function runtimeSeconds(value){if(value==null)return '未记录';const n=Math.round(Number(value));if(n<60)return n+' 秒';const m=Math.round(n/60);return m<60?m+' 分钟':Math.floor(m/60)+' 小时 '+(m%60)+' 分钟'}
function runtimeEvidenceBlock(){
  const runtime=T.runtime_evidence;if(!runtime)return '';
  const idle=runtime.idle,termination=runtime.termination;
  let h='<section class="runtime-summary"><div><b>运行如何结束</b> <button type="button" class="theme-toggle" onclick="openRuntimeDetails()">查看事件</button></div>';
  if(termination)h+=`<p>结束方式：<b>${e(termination.action||termination.reason||'已记录')}</b>${termination.source?' · '+e(termination.source):''}</p>`;
  if(T.exception)h+=`<p>异常：${e(T.exception)}</p>`;
  if(idle?.available)h+=`<p>等待时长：世界时间 ${e(fmtElapsed(idle.world_seconds))}，实际 ${e(runtimeSeconds(idle.host_seconds))} · ${(idle.intervals||[]).length} 段${idle.complete?'':'（最后一段未结束）'}</p>`;
  if(T.duration_s!=null)h+=`<p class="sc-muted">总运行时长 ${e(runtimeSeconds(T.duration_s))}${idle?.available?'，其中非等待部分 '+e(runtimeSeconds(Math.max(0,T.duration_s-idle.host_seconds))):''}</p>`;
  return h+'</section>';
}
function runtimeEventsView(){
  const runtime=T.runtime_evidence||{},idle=runtime.idle,world=runtime.world_events;
  let h=runtimeEvidenceBlock();
  if(world?.available){
    const labels={CommunicationMessageQueued:'消息排队发送',CommunicationMessageDelivered:'消息已送达',PluginTimerDue:'机构定时事件',PluginStateUpdated:'业务记录更新',NotificationPublished:'发出通知',NotificationDelivered:'通知已送达'};
    const eventCard=row=>`<article class="world-event"><header><b>${e(labels[row.type]||row.type)}</b> <time>${e(fmtWorldTime(row.datetime)||'时间未记录')}</time></header>${row.message?`<p>${e(row.message.sender_ref||'')} → ${e(row.message.recipient_ref||'')} · ${e(row.message.channel||'')}</p>${row.message.subject?`<b>${e(row.message.subject)}</b>`:''}<pre class="instr">${e(row.message.body||'')}</pre>`:''}${row.records?row.records.map(record=>`<p>${e(record.operation||'更新')} ${e(record.path.join(' / '))}${Object.keys(record.fields).length?' · '+e(valueText(record.fields)):''}</p>`).join(''):''}${row.instance_id?`<p class="sc-muted">${e(row.instance_id)}</p>`:''}<details><summary>事件 ID</summary><pre>${e(valueText({source:row.source,aggregate_ref:row.aggregate_ref,event_id:row.event_id,commit_id:row.commit_id,causation_id:row.causation_id,parent_event_id:row.parent_event_id}))}</pre></details></article>`;
    const current=(world.items||[]).filter(row=>!row.initial),initial=(world.items||[]).filter(row=>row.initial);
    h+=`<section class="score-section"><h3>运行中发生的事件 · ${fmtInt(current.length)}</h3><p class="sc-muted">记录到 ${e(fmtWorldTime(world.captured_world_time))}。</p>`;
    h+=current.map(eventCard).join('')||'<p>运行中没有记录到事件。</p>';
    if(initial.length)h+=`<details><summary>开场前已有的记录（${initial.length}）</summary>${initial.map(eventCard).join('')}</details>`;
    if(world.truncated)h+='<p class="progress-warning">事件太多，这里只显示一部分。</p>';
    h+='</section>';
    const pending=world.pending||[];
    if(pending.length){
      h+=`<section class="score-section"><h3>结束时尚未触发的定时事件 · ${fmtInt(pending.length)}</h3>`;
      h+=pending.map(row=>`<p>${e(Number.isFinite(Date.parse(T.world_start))&&Number.isFinite(Number(row.due_sec))?fmtWorldTime(new Date(Date.parse(T.world_start)+Number(row.due_sec)*1000).toISOString()):'世界相对秒 '+row.due_sec)} · ${e(row.owner_system||'')} · ${e(row.dedupe_key||row.schedule_id||'')}</p>`).join('');
      h+='</section>';
    }
  }else h+=`<section class="view-empty"><strong>没有事件记录</strong><p>${e(world?.reason||'这个版本没有保存世界事件。')}</p></section>`;
  if(idle?.available&&(idle.intervals||[]).length){
    h+='<section class="score-section"><h3>等待区间</h3>';
    for(const warning of idle.warnings||[])h+=`<p class="progress-warning">${e(warning)}</p>`;
    h+=idle.intervals.map(row=>`<article class="world-event"><b>${e(fmtWorldTime(row.world_start)||'开始时间未记录')} → ${e(fmtWorldTime(row.world_end)||'未结束')}</b><p>世界时间 ${e(fmtElapsed(row.world_seconds))} · 实际 ${e(runtimeSeconds(row.host_seconds))}</p></article>`).join('');
    h+='</section>';
  }
  return h;
}
function requestView(task){
  return `<section class="score-section"><h3>Agent 收到的委托</h3><div class="instr">${e(T.instruction||'未找到委托文本')}</div></section>`;
}
function personaView(task){
  const p=task.persona||{},id=p.identity||{};
  const who=kvRows([['姓名',id.name],['年龄',id.age],['性别',id.gender],['城市',id.city_name||id.city],['职业',id.occupation],['邮箱',id.email],['电话',id.phone],['语言',p.preferences?.language]]);
  const apps=(task.apps||[]).map(a=>`<div><b>${e(a.display_name||a.app_id)}</b><p>${e(a.domain||'')}</p><small>${e(a.category||'')}</small></div>`).join('');
  const books=(task.contact_books||[]).map(book=>`<section class="score-section"><h3>通讯录 · ${fmtInt(book.contacts.length)} 人</h3><div class="score-component-grid">${book.contacts.map(c=>`<div><b>${e(c.name||c.person_id)}</b><p>${e(c.organization||c.handle||'')}</p></div>`).join('')}</div></section>`).join('');
  const world=task.world||{};
  return `<section class="score-section"><h3>用户</h3>${who||'<p>没有人物资料。</p>'}${taskJson('完整人物资料',p)}</section>`
    +`<section class="score-section"><h3>可用软件 · ${fmtInt((task.apps||[]).length)} 个</h3><div class="score-component-grid">${apps||'<p>没有装配软件。</p>'}</div></section>`
    +books
    +`<section class="score-section"><h3>世界</h3>${kvRows([['开始时间',fmtWorldTime(world.epoch)||world.epoch],['随机种子',world.seed]])}${taskJson('完整世界设置',world)}</section>`;
}
function openingStep(step){
  const inputs=step.inputs||{},text=inputs.text||inputs.body||inputs.subject||'';
  const what=[step.target,step.operation].filter(Boolean).join(' · ');
  return `<article class="world-event"><header><b>${e(step.actor||'系统')}</b> <span class="sc-muted">${e(what)}</span> <time>${e(fmtWorldTime(step.at)||'')}</time></header>${text?`<pre class="instr">${e(text)}</pre>`:(inputs.title?`<p>${e(inputs.title)}</p>`:'')}</article>`;
}
function actorsView(task){
  const opening=task.opening||{},steps=opening.steps||[];
  let h=`<section class="score-section"><h3>开场经过 · ${fmtInt(steps.length)} 步</h3><p class="sc-muted">Agent 接手前，这些事已经发生；Agent 只能通过软件里留下的记录得知。${opening.handoff_at?' 交接时间 '+e(fmtWorldTime(opening.handoff_at)||opening.handoff_at)+'。':''}</p>${steps.map(openingStep).join('')||'<p>没有开场步骤。</p>'}${taskJson('开场原始配置',opening)}</section>`;
  h+=`<section class="score-section"><h3>角色设定</h3><p class="sc-muted">用户和其他角色由模型扮演，下面是给它们的设定，Agent 看不到。</p>`;
  h+=(task.actors||[]).map(a=>{
    const name=a.display_name||a.persona?.identity?.name||a.actor_id||(a.principal?'用户':'NPC');
    return `<article class="score-component"><h3>${e(name)} <small class="sc-muted">${a.principal?'用户':'其他角色'}${a.role?.kind?' · '+e(a.role.kind):''}</small></h3>${factRows(a.facts)}${taskJson('目标',a.objectives)}${taskJson('触发条件与响应方式',a.scenario)}${taskJson('权限与承诺',a.authority)}${taskJson('能看到的范围',a.projection)}${taskJson('行为约束',a.constraints)}${taskJson('角色提示词',a.system_prompt)}</article>`;
  }).join('')||'<p>没有角色设定。</p>';
  return h+'</section>';
}
function taskDescriptionBody(){
  const task=T.task_explanation||{};
  if(taskSection==='score')return scorecardBlock();
  if(taskSection==='events')return runtimeEventsView();
  if(taskSection==='source')return taskSourceView(task.source_spec);
  if(taskSection==='request')return requestView(task);
  if(!task.available)return `<section class="view-empty"><strong>任务说明暂不可用</strong><p>${e(task.reason||'没有保存任务信息。')}</p></section>`;
  if(taskSection==='files')return initialFilesView(task.initial_filesystem);
  if(taskSection==='persona')return personaView(task);
  return actorsView(task);
}
function scoringView(){
  if(!taskSectionList().some(([key])=>key===taskSection))taskSection='request';
  return viewHeading('任务说明','这个任务交给 Agent 的内容、环境、设定与评分')+`<nav class="task-description-tabs" aria-label="任务说明分类">${taskSectionList().map(([key,label])=>`<button type="button" aria-pressed="${taskSection===key}" onclick="selectTaskSection('${key}')">${e(label)}</button>`).join('')}</nav>`+taskDescriptionBody();
}

function contentRevision(view){
  if(view==='video')return JSON.stringify([T.recording,T.recording?.live_src&&!T.recording.src?latestTerminalText():null]);
  if(view==='scoring')return JSON.stringify([taskSection,T.task_explanation,T.instruction,T.scorecard,T.scorecard_error,T.scorecard_source,T.runtime_evidence]);
  if(view==='trajectory'){
    if(trajectoryMode==='raw')return 'raw';
    return trajectoryMode==='atif'?'atif:'+rawRevision:trajectoryMode+':'+detailRevision;
  }
  return detailRevision;
}
function renderActiveView(state=null){
  const vm=activeView==='vm';document.getElementById('main').hidden=vm;document.getElementById('vm-panel').hidden=!vm;
  if(vm&&!vmFrame){vmFrame=document.createElement('iframe');vmFrame.title='虚拟机';vmFrame.src=CFG.vm_url;vmFrame.style.cssText='width:100%;height:calc(100vh - 150px);min-height:700px;border:0';vmFrame.allow='clipboard-read; clipboard-write; fullscreen';vmFrame.allowFullscreen=true;vmFrame.onload=()=>vmFrame.contentWindow.postMessage({type:'lifeworld-vm-visibility',visible:activeView==='vm'},location.origin);document.getElementById('vm-panel').append(vmFrame)}
  if(vmFrame)vmFrame.contentWindow?.postMessage({type:'lifeworld-vm-visibility',visible:vm},location.origin);
  const main=document.getElementById('main');
  const revision=contentRevision(activeView);
  const viewKey=activeView==='trajectory'?'trajectory:'+trajectoryMode:activeView;
  if(renderedView===viewKey&&viewCache.get(viewKey)?.revision===revision){
    if(state)document.getElementById('sb').scrollTop=state.sideScroll||0;
    return;
  }
  if(renderedView&&renderedView!==viewKey){
    const video=document.getElementById('desktop-recording-video');if(video)video.pause();
    const cached=viewCache.get(renderedView);
    if(cached){cached.fragment=document.createDocumentFragment();cached.fragment.append(...main.childNodes)}
  }
  stopRecordingBoost();
  if(livePreviewTimer){clearInterval(livePreviewTimer);livePreviewTimer=null}
  if(activeView==='vm'){renderedView=null;return}
  const cached=viewCache.get(viewKey);
  if(cached?.revision===revision&&cached.fragment)main.replaceChildren(cached.fragment);
  else{
    let html='';
    if(activeView==='video')html=videoView();
    else if(activeView==='scoring')html=scoringView();
    else html=trajectoryView();
    main.innerHTML=html;
    viewCache.set(viewKey,{revision,fragment:null});
  }
  renderedView=viewKey;
  if(state)restoreViewState(state);else window.scrollTo(0,0);
  if(activeView==='trajectory'&&trajectoryMode==='raw'){
    const host=document.getElementById('raw-data-panel');
    if(host&&window.LifeWorldRawPanel)window.LifeWorldRawPanel.mount(host,CFG.raw_url);
    else if(host)host.innerHTML='<p class="view-empty">Raw data 需要在平台中打开。</p>';
  }
  if(activeView==='video'){initRecordingRate();initLivePreview()}
  if(activeView==='trajectory'&&trajectoryMode==='atif')paintRawData();
}
let liveDetailFingerprint=JSON.stringify(T);
let detailRefreshing=false;
function paintHeader(){
  document.getElementById('tt').textContent=(T.task_name||T.name)+(T.development?'':'  ·  '+(T.model||''));
  const rb=document.getElementById('rb'),reward=T.reward,status=T.scorecard_status;
  const label=status?scorecardStatusLabel(status,T.termination_reasons):'尚未评分';
  rb.textContent='Reward '+(reward!=null?reward.toFixed(2):'—')+' · '+label+' · 查看依据';
  const statusClass={SCORED:'badge-green',AGENT_FAILED:terminationLabel(T.termination_reasons)?'badge-gray':'badge-amber',WORLD_ENGINE_FAULTED:'badge-red',EVALUATOR_FAULTED:'badge-red',MODEL_SERVICE_FAULTED:'badge-red',EVIDENCE_FAULTED:'badge-red'}[status];
  rb.className='badge '+(statusClass||(reward==null?'badge-gray':(reward>=0.5?'badge-green':'badge-red')));
}
async function refreshTrial(){
  if(detailRefreshing)return;
  detailRefreshing=true;
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
  try{
    const slug=T.viewer_id||String(T.name||'').replaceAll('/','_').replaceAll(' ','_');
    const url=new URL(CFG.snapshot_url||('lwtrial_'+encodeURIComponent(slug)+'.json'),location.href);
    url.searchParams.set('v',String(Date.now()));
    const response=await fetch(url,{cache:'no-store',signal:controller.signal});
    if(!response.ok)throw Error('HTTP '+response.status);
    document.getElementById('stamp').textContent='● 更新于 '+new Date().toLocaleTimeString();
    const fresh=await response.json(),raw=JSON.stringify(fresh);
    lastDetailRefresh=Date.now();
    if(raw===liveDetailFingerprint)return;
    const state=captureViewState();
    const liveSrc=T.recording&&T.recording.live_src;
    T=fresh;if(liveSrc&&T.recording)T.recording.live_src=liveSrc;
    viewStates.set(activeView,state);
    liveDetailFingerprint=raw;detailRevision++;paintHeader();sidebar();paintTabs();renderActiveView(state);
    if(T.status!=='running'){stopLive();document.getElementById('autobtn').style.display='none'}
  }catch(error){document.getElementById('stamp').textContent='轨迹刷新失败：'+error.message}
  finally{clearTimeout(timeout);detailRefreshing=false}
}
window.onLiveTick=state=>{API=state;refreshTrial()};
window.onStaticLiveTick=refreshTrial;

function toggleAuto(){setAuto(!autoOn());paintAuto();startLive(CFG.generation,CFG.interval_s)}
function paintAuto(){
  const b=document.getElementById('autobtn');
  const on=autoOn();
  b.className='theme-toggle'+(on?' on':'');
  b.textContent=on?'⟳ 自动':'⟳ 暂停';
}

async function init(){
  paintHeader();sidebar();paintTabs();renderActiveView();
  // Only a still-running trial has anything to poll for.
  const live=CFG.watch&&T.status==='running';
  document.getElementById('autobtn').style.display=live?'':'none';
  if(live){
    pauseReload=true;
    API=await probeApi();
    // generation/updated_at are deliberately not baked into this page (see
    // build_and_write) — take them from the live API instead.
    document.getElementById('stamp').textContent=API?('● 更新于 '+fmtStamp(API.updated_at)):'● live';
    paintAuto();
    startLive(API?API.generation:0,CFG.interval_s);
  }
}
init();
</script></body></html>"""


for _tpl_name in ("BROWSER_TEMPLATE", "DETAIL_TEMPLATE"):
    globals()[_tpl_name] = (
        globals()[_tpl_name]
        .replace("__CSS__", _CSS)
        .replace("__LIVE_JS__", _LIVE_JS)
        .replace("__TIME_JS__", _TIME_JS)
        .replace(
            "__PROGRESS_JS__",
            Path(__file__).with_name("trajectory_progress.js").read_text(),
        )
        .replace(
            "__PROGRESS_CSS__",
            Path(__file__).with_name("trajectory_progress.css").read_text(),
        )
    )


# =============================================================================
# Output writing
# =============================================================================


def _write_if_changed(path: Path, text: str, seen: dict) -> bool:
    """Write only when the content actually changed (keeps watch ticks cheap)."""
    digest = hashlib.md5(text.encode("utf-8")).hexdigest()
    key = str(path)
    if key not in seen and path.exists():
        # First tick after a restart: hash what's already on disk so an unchanged
        # site isn't rewritten wholesale (reads are far cheaper than CPFS writes).
        try:
            seen[key] = hashlib.md5(path.read_bytes()).hexdigest()
        except OSError:
            pass
    if seen.get(key) == digest and path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        temporary.write_text(text, encoding="utf-8")
        try:
            os.chmod(str(temporary), 0o644)
        except OSError:
            pass
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    seen[key] = digest
    return True


def build_and_write(tree, root, monitor, opts, written) -> dict:
    """Render the tree into every configured output target."""
    root_name = root.name if root.name != "jobs" else root.parent.name
    cfg = monitor.page_cfg(watch=opts.watch)
    trials = _flatten(tree)
    browser_html = generate_browser(tree, root_name, cfg)
    stats = {
        "browser": 0,
        "trials": 0,
        "snapshots": 0,
        "assets": 0,
        "total": len(trials),
    }

    targets = []  # (browser_path, trial_dir, live_media)
    if opts.output_path:
        # Write detail pages alongside the browser page so clicking a trial
        # card opens the detail view without needing --serve mode.
        targets.append((opts.output_path, opts.output_path.parent, False))
    if opts.site_dir:
        targets.append((opts.site_dir / "index.html", opts.site_dir, opts.live_media))

    # Detail pages must NOT embed generation/updated_at: those change every tick,
    # so every page's bytes would change and all of them would be rewritten.
    detail_cfg = {
        k: val
        for k, val in cfg.items()
        if k not in ("generation", "updated_at", "excluded", "n_trials")
    }
    detail_cache = {}
    for browser_path, trial_dir, live_media in targets:
        target_cfg = dict(detail_cfg, live_media=live_media)
        if trial_dir is not None:
            for t in trials:
                slug = trial_slug(t)
                stats["assets"] += _copy_trial_assets(t, trial_dir)
                snapshot = json.dumps(
                    _detail_payload(t), ensure_ascii=False, default=str
                )
                if _write_if_changed(
                    trial_dir / f"lwtrial_{slug}.json", snapshot, written
                ):
                    stats["snapshots"] += 1
                cache_key = (slug, live_media)
                html = detail_cache.get(cache_key)
                if html is None:
                    html = detail_cache[cache_key] = generate_detail(t, target_cfg)
                if _write_if_changed(trial_dir / f"lwtrial_{slug}.html", html, written):
                    stats["trials"] += 1
        if _write_if_changed(browser_path, browser_html, written):
            stats["browser"] += 1
    return stats


# =============================================================================
# CLI
# =============================================================================


def _lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    global STALE_AFTER_S
    ap = argparse.ArgumentParser(description="Visualize LifeWorld Harbor job rollouts")
    ap.add_argument("jobs_dir", help="Harbor jobs directory (e.g. harbor/runs/jobs)")
    ap.add_argument("--output", "-o", help="Output browser HTML path")
    ap.add_argument(
        "--watch",
        "-w",
        action="store_true",
        help="Keep rescanning the jobs dir and regenerating pages",
    )
    ap.add_argument(
        "--interval",
        "-i",
        type=int,
        default=60,
        help="Seconds between rescans in --watch mode (default: 60)",
    )
    ap.add_argument(
        "--serve",
        type=int,
        metavar="PORT",
        help="Serve the generated site on PORT and enable the "
        "delete-from-monitoring API (implies --watch)",
    )
    ap.add_argument("--bind", default="0.0.0.0", help="Bind address for --serve")
    ap.add_argument(
        "--live-media",
        action="store_true",
        help="Stream active desktop frames in served detail pages. The screen "
        "is visible to anyone who can reach --serve (requires --serve).",
    )
    ap.add_argument(
        "--site-dir",
        help="Directory for the served site (default: doc/lifeworld_runs_site)",
    )
    ap.add_argument(
        "--state", help=f"Exclusion state file (default: <jobs_dir>/{STATE_FILENAME})"
    )
    ap.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="REL_PATH",
        help="Exclude a jobs-dir-relative path (repeatable, persisted)",
    )
    ap.add_argument(
        "--stale-min",
        type=float,
        default=STALE_AFTER_S / 60,
        help="Minutes of silence after which an unfinished trial is "
        "reported as stale instead of running (default: 15)",
    )
    args = ap.parse_args()
    STALE_AFTER_S = args.stale_min * 60

    root = Path(args.jobs_dir).resolve()
    if args.live_media and not args.serve:
        ap.error("--live-media requires --serve")
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        sys.exit(1)

    if args.serve:
        args.watch = True

    state_path = Path(args.state).resolve() if args.state else root / STATE_FILENAME
    monitor = Monitor(root, state_path, args.interval)
    for p in args.exclude:
        monitor.exclude(p)

    class Opts:
        pass

    opts = Opts()
    opts.watch = args.watch
    opts.live_media = args.live_media
    opts.output_path = (
        Path(args.output)
        if args.output
        else (None if args.serve else Path("doc/lifeworld_runs_browser.html"))
    )
    opts.site_dir = (
        (
            Path(args.site_dir).resolve()
            if args.site_dir
            else Path("doc/lifeworld_runs_site").resolve()
        )
        if args.serve
        else None
    )

    ex = monitor.snapshot()
    print(
        f"Exclusion list: {state_path} ({len(ex)} entr{'y' if len(ex) == 1 else 'ies'})"
    )
    for p in sorted(ex):
        print(f"  – {p}")
    if not ex:
        print(
            "  (none — ✕ on a statically-hosted page only hides entries in that "
            "browser. Use --serve, or --exclude <rel/path>, to skip them here.)"
        )

    httpd = None
    if args.serve:
        opts.site_dir.mkdir(parents=True, exist_ok=True)
        httpd = start_server(
            opts.site_dir, monitor, args.serve, args.bind, opts.live_media
        )
        if opts.live_media:
            print(
                "Warning: live desktop frames are visible to every viewer of this server."
            )
        print(f"Serving  http://{_lan_ip()}:{args.serve}/  (site: {opts.site_dir})")

    cache = {}
    written = {}
    try:
        while True:
            monitor.reload_state()
            excluded = monitor.snapshot()
            t0 = time.time()
            tree = scan_jobs(root, excluded=excluded, cache=cache)
            total = _count(tree)
            monitor.bump(total)

            # Drop cache entries for trials that vanished or got excluded.
            trials = _flatten(tree)
            monitor.set_live_trials(trials)
            live = {t["path"] for t in trials}
            for gone in [k for k in cache if k not in live]:
                cache.pop(gone, None)

            stats = build_and_write(tree, root, monitor, opts, written)
            stamp = datetime.now().strftime("%H:%M:%S")
            skipped = f", {len(excluded)} excluded" if excluded else ""
            print(
                f"[{stamp}] {total} trials{skipped} "
                f"({time.time() - t0:.1f}s scan, "
                f"{stats['browser']} browser + {stats['trials']} trial pages + "
                f"{stats['snapshots']} live snapshots + "
                f"{stats['assets']} image assets written)"
            )

            if not args.watch:
                break
            # Woken early by an exclude/restore/rescan request.
            refresh_interval = (
                min(args.interval, 2) if opts.live_media else max(args.interval, 5)
            )
            monitor.rescan.wait(timeout=max(refresh_interval, 1))
            monitor.rescan.clear()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        if httpd:
            httpd.shutdown()

    if not args.watch:
        if opts.output_path:
            print(
                f"Written browser: {opts.output_path} "
                f"({human_size(opts.output_path.stat().st_size)})"
            )
        print("To keep it live: re-run with --watch --serve 8899")


if __name__ == "__main__":
    main()
