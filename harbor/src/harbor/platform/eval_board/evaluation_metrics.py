"""Bounded, read-only metric projection for already-authorized evaluation trials.

This module never queries a running environment. The controller's existing
artifacts own the clocks and counters; missing evidence remains missing.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys
from threading import RLock
import time

from contextlib import contextmanager

@contextmanager
def authorized_trial_evidence(row, local_root):
    recorded = row.get("trial_dir")
    if not recorded:
        raise ValueError("Trial directory missing")
    source = Path(recorded).resolve()
    root = Path(local_root).resolve()
    if not source.is_relative_to(root):
        raise ValueError("Trial directory outside trials root")
    yield source

from .cost import TOKEN_FIELDS, trial_cost
from .evaluation_outcome import compact_verifier_result, project_outcome

_JSON_LIMIT = 4 * 1024 * 1024
_TAIL_LIMIT = 128 * 1024
_MAX_COUNTER = 2**53 - 1
_FAULTS = {
    "WORLD_ENGINE_FAULTED",
    "EVALUATOR_FAULTED",
    "MODEL_SERVICE_FAULTED",
    "EVIDENCE_FAULTED",
}


def _object(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    if type(value) not in {int, float}:
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _nanoseconds(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _counter(value):
    # Browser metrics must remain inside JavaScript's exact integer range.
    return type(value) is int and 0 <= value <= _MAX_COUNTER


def _moment(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _seconds(start, end):
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def _file_signature(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_size,
    )


def _fields(value, names):
    return (
        {key: value[key] for key in names if key in value}
        if isinstance(value, dict)
        else value
    )


def _metric_document(path, value):
    # result.json also contains the full config and verifier details. Retain
    # only metric inputs, including identity and malformed values that existing
    # validators must reject. Never keep whole trajectories/configs in the cache.
    if Path(path).name != "result.json":
        return value
    result = _fields(
        value,
        (
            "trial_name",
            "status",
            "failures",
            "finished_at",
            "agent_execution",
            "verifier_result",
            "agent_result",
        ),
    )
    result["has_exception"] = bool(value.get("exception_info"))
    if "agent_execution" in result:
        result["agent_execution"] = _fields(
            result["agent_execution"], ("started_at", "finished_at")
        )
    verifier = result.get("verifier_result")
    if isinstance(verifier, dict):
        result["verifier_result"] = compact_verifier_result(verifier)
    if isinstance(result.get("failures"), list):
        result["failures"] = [
            _fields(value, ("code", "owner", "phase"))
            for value in result["failures"][:64]
        ]
    agent = result.get("agent_result")
    if isinstance(agent, dict):
        agent = _fields(agent, ("n_input_tokens", "n_output_tokens", "metadata"))
        if "metadata" in agent:
            agent["metadata"] = _fields(
                agent["metadata"], ("model_usage_error", "model_usage")
            )
            metadata = agent["metadata"]
            if isinstance(metadata, dict) and "model_usage" in metadata:
                metadata["model_usage"] = _fields(
                    metadata["model_usage"], ("usage_complete",)
                )
        result["agent_result"] = agent
    return result


def _read_raw(path, signature, tail):
    """The stat key invalidates both partial-write errors and completed reads."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular artifact")
        if _file_signature(info) != signature:
            raise ValueError("artifact changed before metric read")
        if not tail:
            if info.st_size > _JSON_LIMIT:
                raise ValueError("artifact exceeds metric read budget")
            raw = stream.read(_JSON_LIMIT + 1)
            if len(raw) > _JSON_LIMIT:
                raise ValueError("artifact grew beyond metric read budget")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("artifact must contain an object")
            return _metric_document(path, value)
        offset = max(0, info.st_size - _TAIL_LIMIT)
        stream.seek(offset)
        raw = stream.read(_TAIL_LIMIT)
    # An append can end in an incomplete record. Neither that record nor the
    # first partially read line is accepted as a complete clock observation.
    lines = raw.split(b"\n")
    lines.pop()
    if offset and lines:
        lines.pop(0)
    result = []
    for line in reversed(lines):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("journal record must contain an object")
        result.append(value)
    return result


def _retained_bytes(value):
    """Bound parsed Python storage, rather than only the serialized JSON size."""
    seen = set()
    pending = [value]
    size = 0
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        size += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return size


class _ArtifactCache:
    """Byte-bounded LRU; a path keeps only its latest observed file version.

    Fixed stripes coalesce concurrent reads without an unbounded lock registry.
    Other stripes can read independently; no disk I/O holds the cache lock.
    """

    def __init__(self, budget):
        self.budget = budget
        self.bytes_used = 0
        self.entries = OrderedDict()
        self.lock = RLock()
        self.readers = [RLock() for _ in range(32)]

    def __call__(self, path, signature, tail):
        key = (path, tail)
        with self.readers[hash(key) % len(self.readers)]:
            with self.lock:
                entry = self.entries.pop(key, None)
                if entry is not None:
                    if entry[0] == signature:
                        self.entries[key] = entry
                        return entry[1]
                    self.bytes_used -= entry[2]
            value = _read_raw(path, signature, tail)
            weight = _retained_bytes((key, signature, value)) + 128
            if weight <= self.budget:
                with self.lock:
                    while self.entries and self.bytes_used + weight > self.budget:
                        _, old = self.entries.popitem(last=False)
                        self.bytes_used -= old[2]
                    self.entries[key] = (signature, value, weight)
                    self.bytes_used += weight
            return value

    def cache_clear(self):
        with self.lock:
            self.entries.clear()
            self.bytes_used = 0


# Usage ledgers have a separate allowance so large result/journal documents
# cannot evict every retry's cost. These limits include parsed object storage.
_read_file = _ArtifactCache(16 * 1024 * 1024)
_read_ledger = _ArtifactCache(4 * 1024 * 1024)
_LEDGER = "model-usage.json"


class _Artifacts:
    def __init__(self, row, root, warnings):
        self.row = row
        self.root = root
        self.warnings = warnings
        self.updated_at = None
        self.timestamps = {}
        self.path = None
        self.owner = ExitStack()

    def __enter__(self):
        try:
            self.path = self.owner.enter_context(
                authorized_trial_evidence(self.row, self.root)
            )
        except BlockingIOError:
            self.warnings.append("运行制品正在归档交接，指标稍后重试")
        except (KeyError, TypeError, ValueError, OSError):
            self.warnings.append("运行制品目录与记录身份不符，未读取指标")
        return self

    def __exit__(self, *exception):
        return self.owner.__exit__(*exception)

    def read(self, name, *, tail=False):
        if self.path is None:
            return None
        path = self.path
        try:
            for part in Path(name).parts:
                path /= part
                if path.is_symlink():
                    raise ValueError("artifact symlinks are not followed")
            info = path.stat()
            signature = _file_signature(info)
            reader = _read_ledger if name == _LEDGER else _read_file
            value = reader(str(path), signature, tail)
            moment = datetime.fromtimestamp(info.st_mtime, UTC)
            self.timestamps[name] = moment.isoformat()
            if self.updated_at is None or moment > self.updated_at:
                self.updated_at = moment
            return value
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeError, OverflowError):
            # Never include artifact contents, raw exceptions or private paths.
            self.warnings.append(f"{name} 无法读取或格式无效")
            return None


def _execution(row, result, lifecycle, now):
    timing = _object(result.get("agent_execution"))
    start, end = _moment(timing.get("started_at")), _moment(timing.get("finished_at"))
    budget = None
    entered = False
    for event in lifecycle.get("events", []):
        if not isinstance(event, dict):
            continue
        moment = _moment(event.get("occurred_at"))
        if event.get("phase") == "agent_execution":
            if not entered:
                start = start or moment
                budget = _seconds(moment, _moment(event.get("deadline_at")))
                entered = True
        elif entered and moment is not None:
            end = end or moment
            break
    if row.get("lifecycle_phase") == "agent_execution":
        phase_start = _moment(row.get("phase_started_at"))
        start = start or phase_start
        budget = budget or _seconds(phase_start, _moment(row.get("phase_deadline_at")))
    if (
        end is None
        and row.get("state") in {"active", "running"}
        and (
            row.get("lifecycle_phase") == "agent_execution"
            or entered
            or timing.get("started_at")
        )
    ):
        end = now
    return _seconds(start, end), budget if budget and budget > 0 else None


_BUDGET_ENDINGS = frozenset({"agent_timeout", "world_deadline"})


def _budget_failure(failure):
    return (
        isinstance(failure, dict)
        and failure.get("status") == "AGENT_FAILED"
        and failure.get("owner") == "agent"
        and failure.get("code") in _BUDGET_ENDINGS
    )


def _budget_ending(row, result, termination=None):
    """True when every recorded failure is an agent budget ending (I-1).

    A world deadline is always a normal ending. A real-time limit is one too,
    unless the controller recorded that the agent was not idle-waiting on the
    world when it fired (``idle_wait`` false): then it may be a hang and stays
    an error. Receipts without ``idle_wait`` predate the field and keep the
    budget interpretation the catalog already applies.
    """
    failures = row.get("trial_failures")
    if not isinstance(failures, list) or not failures:
        failures = result.get("failures")
    if not isinstance(failures, list) or not failures:
        return False
    if not all(_budget_failure(failure) for failure in failures):
        return False
    termination = termination if isinstance(termination, dict) else {}
    if any(f.get("code") == "agent_timeout" for f in failures):
        return termination.get("idle_wait") is not False
    return True


def _execution_has_error(row, result, termination=None):
    if _budget_ending(row, result, termination):
        return False
    return bool(
        row.get("trial_failures")
        or result.get("failures")
        or result.get("has_exception")
        or row.get("error") not in (None, "", "UNSCORED")
    )


def _score_status(row, result, warnings, termination=None):
    state = row.get("state", "unknown")
    outcome = result.get("status") or row.get("trial_status")
    if isinstance(row.get("trial_status"), str) and row["trial_status"] in _FAULTS:
        # A controller crash can leave an initial SCORED result on disk. The
        # committed infrastructure failure must still exclude that attempt.
        outcome = row["trial_status"]
    invalid_outcome = outcome is not None and not isinstance(outcome, str)
    if invalid_outcome:
        warnings.append("运行结果状态格式无效")
        outcome = None
    verifier = _object(row.get("verifier_result")) or _object(
        result.get("verifier_result")
    )
    raw = _object(verifier.get("rewards")).get("lifeworld_score")
    score = _number(raw)
    if raw is not None and (score is None or score > 1):
        warnings.append("评分不是有效的 0–1 数值")
        score = None
    if invalid_outcome:
        score = None
    if outcome in _FAULTS or outcome in {"UNSCORED", "ABANDONED", "EXPIRED"}:
        score = None
    if outcome in _FAULTS:
        return "failed", score
    if (
        outcome == "UNSCORED"
        and state in {"completed", "failed"}
        and not _execution_has_error(row, result, termination)
    ):
        # The committed result owns scoring. Older catalog projections marked
        # every non-SCORED result failed, including a normal no-verifier ending.
        return "unscored", None
    if score is not None:
        return "scored", score
    if _budget_ending(row, result, termination):
        # A world deadline or an idle real-time limit is a normal ending; with
        # no verifier score it is completed without a score (I-1).
        return "unscored", None
    if state == "failed" or outcome == "AGENT_FAILED":
        return "failed", None
    if state in {"closed", "expired", "stopping"} or outcome in {
        "ABANDONED",
        "EXPIRED",
    }:
        return "stopped", None
    if state == "completed" or result.get("finished_at"):
        return "completed", None
    if state == "verifying":
        return "verifying", None
    if state in {"active", "running"}:
        return "running", None
    if state in {"provisioning", "ready"}:
        return "provisioning", None
    return state if state == "queued" else "unknown", None


def _valid_bucket(bucket):
    return (
        isinstance(bucket, dict)
        and type(bucket.get("usage_complete")) is bool
        and _counter(bucket.get("requests"))
        and all(
            key in bucket and (bucket[key] is None or _counter(bucket[key]))
            for key in TOKEN_FIELDS
        )
    )


def valid_ledger(ledger, trial_id):
    """Validate identity, agent counters and the optional all-principal buckets."""
    fields = TOKEN_FIELDS
    valid = (
        isinstance(ledger, dict)
        and ledger.get("schema_id") == "lifeworld.model-usage"
        and ledger.get("trial") == trial_id
        and ledger.get("principal") == "agent"
        and ledger.get("source") == "litellm_dump"
        and type(ledger.get("usage_complete")) is bool
        and ("requests" not in ledger or _counter(ledger["requests"]))
        and all(ledger.get(key) is None or _counter(ledger[key]) for key in fields)
        and all(
            _counter(ledger.get(key))
            for key in (
                "unknown_requests",
                "provider_attempts",
                "unmeasured_provider_attempts",
            )
        )
        and all(key in ledger for key in fields)
        and (
            ledger.get("requests") != 0
            or (
                ledger.get("usage_complete") is True
                and all(ledger[key] == 0 for key in fields)
            )
        )
        and (
            not ledger["usage_complete"]
            or all(ledger[key] is not None for key in fields)
            and ledger["unknown_requests"] == 0
            and ledger["unmeasured_provider_attempts"] == 0
        )
    )
    if not valid or "by_principal_model" not in ledger:
        return valid
    lines = ledger["by_principal_model"]
    return isinstance(lines, list) and all(
        _valid_bucket(line)
        and isinstance(line.get("principal"), str)
        and line["principal"]
        and isinstance(line.get("model"), str)
        and line["model"]
        for line in lines
    )


def _ledger(row, artifacts, warnings):
    """Return (ledger, readable): readable is False for unreadable/invalid files."""
    errors_before = len(warnings)
    ledger = artifacts.read(_LEDGER)
    if len(warnings) > errors_before:
        return None, False
    if ledger is not None and not valid_ledger(ledger, row["id"]):
        warnings.append("模型用量身份或计数无效")
        return None, False
    return ledger, True


def _tokens(row, result, ledger, readable, warnings):
    if not readable:
        return None, None
    if ledger is not None:
        fields = TOKEN_FIELDS
        total = (
            sum(ledger[key] for key in fields)
            if all(ledger[key] is not None for key in fields)
            else None
        )
        if total is not None and not _counter(total):
            warnings.append("Token 总计超出可安全展示的数值范围")
            return None, None
        return total, ledger["usage_complete"]
    context = _object(row.get("agent_result")) or _object(result.get("agent_result"))
    metadata = _object(context.get("metadata"))
    if metadata.get("model_usage_error"):
        warnings.append("模型用量记录无效")
        return None, None
    incoming, outgoing = context.get("n_input_tokens"), context.get("n_output_tokens")
    if all(_counter(value) for value in (incoming, outgoing)):
        # Harbor's input counter already includes cached tokens.
        complete = _object(metadata.get("model_usage")).get("usage_complete")
        total = incoming + outgoing
        if not _counter(total):
            warnings.append("Token 总计超出可安全展示的数值范围")
            return None, None
        return total, complete if type(complete) is bool else None
    if incoming is not None or outgoing is not None:
        warnings.append("模型 Token 计数无效或超出可安全展示的数值范围")
    return None, None


def _world_elapsed(artifacts, warnings, trial_id, *, opening_is_live=False):
    bootstrap = artifacts.read("native-bootstrap.json")
    if bootstrap is None:
        return None, None, False, None
    handoff = _object(bootstrap.get("handoff"))
    fields = (
        "world_start_ns",
        "world_ready_ns",
        "world_initial_input_ns",
        "initial_input_receipt",
    )
    if (
        bootstrap.get("schema_id") != "lifeworld.native-bootstrap"
        or any(not _nanoseconds(handoff.get(key)) for key in fields)
        or not handoff[fields[0]] <= handoff[fields[1]] <= handoff[fields[2]]
    ):
        warnings.append("原生世界起点记录无效")
        return None, None, False, None
    origin = handoff["world_initial_input_ns"] / 1e9
    errors_before = len(warnings)
    capture = artifacts.read("verifier/world_snapshot_capture.json")
    if len(warnings) > errors_before:
        return None, None, False, origin
    if capture is not None:
        end = _moment(capture.get("world_time"))
        if (
            capture.get("schema_id") == "harbor.lifeworld-owner-snapshot-capture"
            and capture.get("status") == "complete"
            and end is not None
            and end.timestamp() >= origin
        ):
            sampled = _moment(capture.get("captured_at"))
            return (
                end.timestamp() - origin,
                sampled.isoformat()
                if sampled
                else artifacts.timestamps.get("verifier/world_snapshot_capture.json"),
                False,
                origin,
            )
        warnings.append("终态世界快照时间记录无效")
        return None, None, False, origin
    observations = []
    clock = artifacts.read("world-clock.json")
    if clock is not None:
        epoch, relative, current = (
            clock.get("epoch_ns"),
            clock.get("relative_ns"),
            clock.get("world_time_ns"),
        )
        observed = _moment(clock.get("observed_at"))
        if (
            clock.get("schema_id") == "lifeworld.world-clock-observation"
            and clock.get("trial") == trial_id
            and isinstance(clock.get("run_id"), str)
            and clock["run_id"]
            and ("run_id" not in bootstrap or bootstrap["run_id"] == clock["run_id"])
            and all(_nanoseconds(value) for value in (epoch, relative, current))
            and epoch + relative == current
            and epoch <= handoff["world_initial_input_ns"] <= current
            and clock.get("world_initial_input_ns") == handoff["world_initial_input_ns"]
            and clock.get("initial_input_receipt") == handoff["initial_input_receipt"]
            and observed is not None
        ):
            observations.append((current / 1e9, observed.isoformat()))
        else:
            warnings.append("运行时世界时钟记录身份或时间无效")
    for item in artifacts.read("agent/world-idle.jsonl", tail=True) or []:
        progress = _object(item.get("progress"))
        epoch, current = progress.get("epoch_ns"), progress.get("world_now_ns")
        if (
            progress.get("status") == "captured"
            and all(_nanoseconds(value) for value in (epoch, current))
            and _nanoseconds(epoch + current)
        ):
            observations.append(
                (
                    (epoch + current) / 1e9,
                    artifacts.timestamps.get("agent/world-idle.jsonl"),
                )
            )
            break
    for item in artifacts.read("agent/native-events.timing.jsonl", tail=True) or []:
        when = _moment(item.get("world_time"))
        if (
            when is not None
            and _moment(item.get("host_observed_at")) is not None
            and isinstance(item.get("source_id"), str)
            and item["source_id"]
            and type(item.get("line")) is int
        ):
            observations.append(
                (when.timestamp(), _moment(item["host_observed_at"]).isoformat())
            )
            break
    live = artifacts.read("media/desktop/live.json")
    if live and live.get("schema_id") == "lifeworld.desktop-live-preview":
        source = _object(live.get("source"))
        ns, receipt = source.get("world_time_ns"), source.get("receipt")
        if _nanoseconds(ns) and type(receipt) is int and receipt >= 0:
            observations.append(
                (ns / 1e9, artifacts.timestamps.get("media/desktop/live.json"))
            )
    values = [
        (value - origin, observed)
        for value, observed in observations
        if value >= origin
    ]
    if values:
        elapsed, observed = max(values, key=lambda item: item[0])
        return elapsed, observed, True, origin
    # Opening is itself a trustworthy observation. Keep it visibly a lower
    # bound, never advance it using elapsed host time during fast-forward.
    if opening_is_live:
        return 0.0, artifacts.timestamps.get("native-bootstrap.json"), True, origin
    return None, None, False, origin


def _world_budget(deadline, origin, warnings):
    if deadline is None:
        return None, "unbounded", None
    end = _moment(deadline)
    if end is None:
        warnings.append("任务世界截止时间格式无效")
        return None, "invalid", None
    if origin is None:
        return None, "pending", end.isoformat()
    seconds = end.timestamp() - origin
    if seconds <= 0:
        warnings.append("任务世界截止时间不晚于开场时间")
        return None, "invalid", end.isoformat()
    return seconds, "bounded", end.isoformat()


_WORLD_MONEY = "world-money.json"
_MONEY_FIELDS = (
    "spent_cents",
    "refunded_cents",
    "net_cents",
    "pending_cents",
    "cart_cents",
    "received_cents",
)


def _world_money(row, artifacts, warnings):
    """Simulated in-world money of this attempt; never model/API spend.

    Returns (world_money, detail). ``world_money`` is the net spend
    ``{amount, currency}`` only for a complete, single-currency document (a
    complete document with no movement is a true zero, currency ``None``).
    """
    errors_before = len(warnings)
    document = artifacts.read(_WORLD_MONEY)
    if len(warnings) > errors_before:
        return None, None
    if document is None:
        warnings.append("模拟资金支出尚未统计")
        return None, None
    currencies = document.get("currencies")
    valid = (
        document.get("schema_id") == "lifeworld.world-money"
        and document.get("trial") in {None, row["id"]}
        and type(document.get("complete")) is bool
        and isinstance(currencies, dict)
        and len(currencies) <= 16
        and all(
            isinstance(code, str)
            and 0 < len(code) <= 16
            and isinstance(bucket, dict)
            and all(
                type(bucket.get(key)) is int and abs(bucket[key]) <= _MAX_COUNTER
                for key in (*_MONEY_FIELDS, "count")
            )
            for code, bucket in currencies.items()
        )
    )
    if not valid:
        warnings.append("模拟资金记录身份或格式无效")
        return None, None
    amounts = [
        {
            "currency": code,
            "count": bucket["count"],
            **{key[:-6]: bucket[key] / 100 for key in _MONEY_FIELDS},
        }
        for code, bucket in sorted(currencies.items())
    ]
    payees = [
        {
            "payee": str(item.get("payee", ""))[:120],
            "currency": item.get("currency"),
            "net": item["net_cents"] / 100,
            "pending": item.get("pending_cents", 0) / 100,
            "cart": item.get("cart_cents", 0) / 100,
        }
        for item in document.get("by_payee") or []
        if isinstance(item, dict) and type(item.get("net_cents")) is int
    ][:20]
    reasons = [
        str(reason)[:200]
        for reason in document.get("incomplete_reasons") or []
        if isinstance(reason, str)
    ][:10]
    detail = {
        "complete": document["complete"],
        "incomplete_reasons": reasons,
        "amounts": amounts,
        "by_payee": payees,
        "line_items": len(document.get("line_items") or []),
        "handoff_at": document.get("handoff_at")
        if isinstance(document.get("handoff_at"), str)
        else None,
    }
    if not document["complete"]:
        warnings.append("模拟资金统计不完整")
        return None, detail
    if not amounts:
        return {"amount": 0, "currency": None}, detail
    if len(amounts) == 1:
        return {"amount": amounts[0]["net"], "currency": amounts[0]["currency"]}, detail
    return None, detail


def _cost(row, ledger, prices):
    return trial_cost(
        ledger,
        prices or {},
        fallback_model=row.get("model_name"),
        at=_moment(row.get("created_at")),
    )


def attempt_cost(row: dict, *, trials_dir: Path, prices: dict | None) -> dict:
    """Price a superseded retry attempt from its small usage ledger only.

    Results, lifecycles and journals of superseded attempts are never read;
    the ledger goes through the same archive identity and symlink checks.
    """
    warnings = []
    with _Artifacts(row, trials_dir, warnings) as artifacts:
        ledger, _ = _ledger(row, artifacts, warnings)
        return _cost(row, ledger, prices)


def attempt_accounting(
    row: dict, *, trials_dir: Path, prices: dict | None, include_money=False
) -> dict:
    """Read only small ledgers and lifecycle events, including superseded runs.

    Historical result payloads and native/model trajectories are not opened.
    World money is requested only for each experiment's latest logical runs.
    """
    from .experiment_statistics import phase_durations

    warnings = []
    with _Artifacts(row, trials_dir, warnings) as artifacts:
        ledger, readable = _ledger(row, artifacts, warnings)
        known = (
            [ledger[field] for field in TOKEN_FIELDS if ledger[field] is not None]
            if ledger is not None
            else []
        )
        total = sum(known) if known else None
        complete = ledger is not None and ledger["usage_complete"]
        available = readable and ledger is not None
        if ledger is None and readable:
            # Legacy catalog counters already include cached input. Reuse the
            # existing projection rule without opening an old result payload.
            total, completeness = _tokens(row, {}, None, True, warnings)
            available = total is not None
            complete = completeness is True
        if total is not None and not _counter(total):
            total = None
            warnings.append("Token 总计超出可安全展示的数值范围")
        result = {
            "cost": _cost(row, ledger, prices),
            "token_accounting": {
                "available": available,
                "known_total": total,
                "complete": complete and total is not None,
            },
            "phase_durations": phase_durations(
                artifacts.read("lifecycle.json"), row["id"], row.get("created_at")
            ),
            "warnings": warnings,
        }
        if include_money:
            result["world_money"], result["world_money_detail"] = _world_money(
                row, artifacts, warnings
            )
        return result


def project_trial(
    row: dict, *, trials_dir: Path, now: datetime, prices: dict | None = None
) -> dict:
    """Project one authorized preview; never use caller-supplied file paths."""
    if now.tzinfo is None:
        raise ValueError("Evaluation time must include a timezone")
    warnings = []
    with _Artifacts(row, trials_dir, warnings) as artifacts:
        return _project_trial(row, artifacts, now, prices, warnings)


def _project_trial(row, artifacts, now, prices, warnings):
    result = artifacts.read("result.json") or {}
    lifecycle = artifacts.read("lifecycle.json") or {}
    if result.get("trial_name") is not None and result["trial_name"] != row["id"]:
        warnings.append("运行结果身份不符")
        result = {}
    lifecycle_name = _object(lifecycle.get("identity")).get("trial_name")
    if (lifecycle_name is not None and lifecycle_name != row["id"]) or not isinstance(
        lifecycle.get("events", []), list
    ):
        warnings.append("运行计时身份或事件格式无效")
        lifecycle = {}
    elapsed, budget = _execution(row, result, lifecycle, now.astimezone(UTC))
    termination = artifacts.read("agent-termination.json")
    status, score = _score_status(row, result, warnings, termination)
    outcome = project_outcome(
        row, result, score, infrastructure_faults=_FAULTS, warnings=warnings
    )
    if outcome["evaluation_valid"] is False:
        score = None
        if status == "scored":
            status = (
                "failed"
                if outcome["execution_status"] in _FAULTS
                or (
                    (
                        outcome["execution_status"] == "AGENT_FAILED"
                        or row.get("state") == "failed"
                    )
                    and not _budget_ending(row, result, termination)
                )
                else "completed"
            )
    ledger, readable = _ledger(row, artifacts, warnings)
    tokens, complete = _tokens(row, result, ledger, readable, warnings)
    cost = _cost(row, ledger, prices)
    world, world_observed, world_lower_bound, world_origin = _world_elapsed(
        artifacts,
        warnings,
        row["id"],
        opening_is_live=row.get("state") in {"active", "running", "verifying"},
    )
    world_budget, world_budget_status, deadline = _world_budget(
        row.get("world_deadline_at"), world_origin, warnings
    )
    if world is None:
        warnings.append("世界时长尚无可信记录")
    if tokens is None:
        warnings.append("Token 用量尚未提供")
    elif complete is False:
        warnings.append("Token 用量尚未统计完整")
    world_money, world_money_detail = _world_money(row, artifacts, warnings)
    return {
        "state": "completed" if status == "unscored" else row.get("state", "unknown"),
        "status": status,
        "score": score,
        "execution_has_error": _execution_has_error(row, result, termination),
        **outcome,
        "elapsed_seconds": elapsed,
        "budget_seconds": budget if budget is not None else 36000,
        "budget_source": "trial" if budget is not None else "evaluation_default",
        "world_elapsed_seconds": world,
        "world_observed_at": world_observed,
        "world_elapsed_is_lower_bound": world_lower_bound,
        "world_budget_seconds": world_budget,
        "world_budget_status": world_budget_status,
        "world_deadline_at": deadline,
        "world_started_at": datetime.fromtimestamp(world_origin, UTC).isoformat()
        if world_origin is not None
        else None,
        "tokens": tokens,
        "tokens_complete": complete,
        # Simulated in-world money (net spend after handoff, latest attempt only).
        "world_money": world_money,
        "world_money_detail": world_money_detail,
        # Agent model spend of this attempt; never simulated in-world money.
        "cost": cost,
        "warnings": warnings,
        "updated_at": artifacts.updated_at.isoformat()
        if artifacts.updated_at
        else None,
    }


# Terminal Trials rarely change once their row is final: projecting them
# again repeats ~10 artifact stats and reads on shared storage (about 23 ms
# per Trial on CPFS; 468 Trials took 11-19 s per board view).
#
# An entry is keyed by the complete row and the price table, so a row change
# (retry, rescoring, state) or a price change projects afresh at once. Late
# artifact writes (e.g. a judge result after the row is final) are caught by
# the artifact directories' mtimes, re-checked at most every _REVALIDATE_SEC:
# stat-ing four directories per Trial on every view alone cost ~8.5 s for 468
# Trials on CPFS. Failed Trials keep their warnings ("no world time record")
# forever, so warnings never prevent caching. Live Trials depend on ``now``
# and their growing artifacts, so they never cache.
_TERMINAL_STATES = frozenset({"completed", "failed", "closed", "expired"})
_PROJECTION_CACHE_LIMIT = 32768
_PROJECTION_CACHE_BYTES = 64 * 1024 * 1024
# v3.6 I-12: a board view covers ~15k attempts. Revalidating each terminal
# attempt every minute (four CPFS stats under an ownership lock) cost 8-55 s.
# The latest attempt of each cell revalidates every 10 minutes (operator
# backfills such as backfill_world_money may still reseal a committed archive).
# Superseded attempts (``stable=True``: a later attempt of the same logical cell
# exists) never revalidate once cached; they are ~96% of a board's attempts.
_REVALIDATE_SEC = 600.0
_projections: dict = {}
_attempt_costs: dict = {}
_attempt_accounting: dict = {}
_projection_locks = [RLock() for _ in range(32)]
_projection_cache_lock = RLock()
_clock = time.monotonic


# Directories holding every artifact the projection reads. Trial metadata is
# replaced atomically (temp file + rename), so a late write changes its
# directory's mtime.
_ARTIFACT_DIRECTORIES = ("", "agent", "media/desktop", "verifier")


def _directory_signature(root: Path):
    signature = [str(root)]
    for name in _ARTIFACT_DIRECTORIES:
        try:
            path = root
            for part in Path(name).parts:
                path /= part
                if path.is_symlink():
                    return None
            info = path.stat()
            signature.append((name, info.st_dev, info.st_ino, info.st_mtime_ns))
        except FileNotFoundError:
            signature.append((name, None, None))
        except OSError:
            return None
    return tuple(signature)


def _cache_key(row: dict, trials_dir: Path, prices: dict | None):
    if row.get("state") not in _TERMINAL_STATES:
        return None
    try:
        # Retain a fingerprint, not the potentially large verifier payload.
        # The archive authority is part of the key even when the row is stable.
        fingerprint = hashlib.sha256(
            json.dumps(
                (row, prices, os.environ.get("LIFEWORLD_TRIAL_ARCHIVE_DIR")),
                sort_keys=True,
                default=str,
            ).encode()
        ).digest()
        return (str(trials_dir), row["id"]), fingerprint
    except (KeyError, TypeError, ValueError):
        return None


def _cached(cache: dict, key, row: dict, trials_dir: Path, compute, *, stable=False):
    """Return a cached terminal value, revalidating artifacts periodically.

    ``stable`` marks evidence nothing can still write (see _REVALIDATE_SEC).
    """
    if key is None:
        return compute()
    identity, fingerprint = key
    with _projection_locks[hash(identity) % len(_projection_locks)]:
        return _cached_terminal(
            cache, identity, fingerprint, row, trials_dir, compute, stable=stable
        )


def _cached_terminal(cache, identity, fingerprint, row, trials_dir, compute, *, stable=False):
    with _projection_cache_lock:
        entry = cache.get(identity)
    now = _clock()
    if entry is not None and entry[0] == fingerprint:
        _, value, signature, checked, weight = entry
        if stable or now - checked < _REVALIDATE_SEC:
            return _copy(value)
    else:
        entry = None
    # Hold the same ownership lock across signature and projection. Reclamation
    # cannot turn a valid snapshot into a cacheable, transient missing result.
    with ExitStack() as owner:
        try:
            root = owner.enter_context(authorized_trial_evidence(row, trials_dir))
        except (KeyError, TypeError, ValueError, OSError):
            # Busy or invalid ownership is never cached: a subsequent request
            # must see a completed handoff immediately, without a 60-second wait.
            return compute()
        current = _directory_signature(root)
        if entry is not None and current is not None and current == signature:
            with _projection_cache_lock:
                if cache.get(identity) is entry:
                    cache[identity] = (fingerprint, value, signature, now, weight)
            return _copy(value)
        value = compute()
        if current is not None:
            _save_projection(cache, identity, fingerprint, value, current, now)
        return value


def _save_projection(cache, identity, fingerprint, value, signature, now):
    entry = (fingerprint, _copy(value), signature, now)
    weight = _retained_bytes((identity, entry)) + 128
    with _projection_cache_lock:
        cache.pop(identity, None)
        if weight > _PROJECTION_CACHE_BYTES:
            return
        used = sum(item[-1] for item in cache.values())
        while cache and (
            len(cache) >= _PROJECTION_CACHE_LIMIT
            or used + weight > _PROJECTION_CACHE_BYTES
        ):
            used -= cache.pop(next(iter(cache)))[-1]
        # Only the latest row/price version of each Trial is retained.
        cache[identity] = (*entry, weight)


def _copy(value: dict) -> dict:
    return json.loads(json.dumps(value))


def cached_project_trial(
    row: dict, *, trials_dir: Path, now: datetime, prices: dict | None = None
) -> dict:
    """project_trial, reusing the projection of an unchanged terminal Trial."""
    return _cached(
        _projections,
        _cache_key(row, trials_dir, prices),
        row,
        trials_dir,
        lambda: project_trial(row, trials_dir=trials_dir, now=now, prices=prices),
    )


def cached_attempt_cost(row: dict, *, trials_dir: Path, prices: dict | None) -> dict:
    """attempt_cost, reusing the price of an unchanged terminal attempt."""
    return _cached(
        _attempt_costs,
        _cache_key(row, trials_dir, prices),
        row,
        trials_dir,
        lambda: attempt_cost(row, trials_dir=trials_dir, prices=prices),
    )


def cached_attempt_accounting(
    row: dict,
    *,
    trials_dir: Path,
    prices: dict | None,
    include_money=False,
    superseded=False,
) -> dict:
    """attempt_accounting; ``superseded`` attempts never revalidate once cached."""
    return _cached(
        _attempt_accounting,
        _cache_key(
            {**row, "accounting_include_money": include_money}, trials_dir, prices
        ),
        row,
        trials_dir,
        lambda: attempt_accounting(
            row, trials_dir=trials_dir, prices=prices, include_money=include_money
        ),
        stable=superseded,
    )
