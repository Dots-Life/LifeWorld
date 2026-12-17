"""Export the CUA proxy's JSONL format from recorded provider conversations.

Role isolation precedes prefix matching. The shared cc-tito implementation owns
the trajectory objects and serialization; original per-request evidence remains
available independently of this conversation view.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, UUID, uuid5

from cc_tito_trajectory import TrajectoryStore

from .trajectory_protocols import provider_conversation
from .model_evidence_records import read_record, write_record


def _session(record):
    raw = record["raw"]
    metadata = raw.get("client_metadata") or {}
    if metadata.get("session_id"):
        return str(metadata["session_id"])
    user_id = (raw.get("metadata") or {}).get("user_id")
    if isinstance(user_id, str) and user_id.startswith("{"):
        # This is the current Claude CLI identity format, not free user text.
        value = json.loads(user_id)
        return str(UUID(value["session_id"]))
    return ""


def _actor_sessions(directory):
    identities = {}
    for path in directory.glob("*/sessions/*/identity.json"):
        scope = json.loads((path.parents[2] / "scope.json").read_text())
        value = json.loads(path.read_text())
        key = (scope["principal"], value["session_id"])
        if key in identities:
            raise ValueError("Duplicate Actor session ownership")
        identities[key] = value["actor_id"]
    return identities


def _stamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


def _usage_complete(records):
    return all(record["usage_known"] for record in records)


def _matches_cua_prefix(item, messages):
    """Use cc-tito matching while keeping the exact-prefix fast path.

    The fast path avoids re-normalizing/hash-comparing already identical image
    blocks. The fallback is the pinned CUA matcher and handles string versus
    multimodal-list presentation changes.
    """
    prefix = messages[: len(item.messages)]
    return item.messages == prefix or item.matches_prefix(messages)


class CuaTrajectoryExporter:
    """Spool only provider conversations while the original records are read once.

    Gateway records repeat large requests across retries and streaming events.
    Temporary normalized inputs avoid rereading those records or retaining the
    whole trial in memory. The spool stays on the trial's evidence storage, since
    long conversations can exceed the controller's system temporary filesystem.
    Sorting uses small scalar descriptors only.
    """

    def __init__(self, trial: str, records_dir: Path, output: Path, *, resumable=False):
        self.trial = trial
        self.records_dir = records_dir
        self.output = output
        self.temporary = (
            None
            if resumable
            else TemporaryDirectory(prefix=".lifeworld-cua-export-", dir=records_dir)
        )
        self.prepared = (
            records_dir / ".prepared"
            if self.temporary is None
            else Path(self.temporary.name)
        )
        self.prepared.mkdir(exist_ok=True)
        self.order = []
        self.request_ids = set()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.temporary is not None:
            self.temporary.cleanup()

    def add(self, record):
        request_id = record["request_id"]
        UUID(request_id)
        if record["trial"] != self.trial or request_id in self.request_ids:
            raise ValueError(
                "Model conversation export scope differs from its manifest"
            )
        self.request_ids.add(request_id)
        value = {
            key: record[key]
            for key in ("request_id", "principal", "model", "started_at", "state")
        }
        value["finished_at"] = record.get("finished_at", record["started_at"])
        value["session"] = _session(record)
        value["conversation"] = provider_conversation(record)
        if value["conversation"] is not None:
            value["conversation"] = list(value["conversation"])
        path = self.prepared / (request_id + ".json")
        write_record(path, value, durable=self.temporary is None)
        self.order.append((record["started_at"], request_id))

    def add_prepared(self, request_id, started_at):
        UUID(request_id)
        if request_id in self.request_ids:
            raise ValueError("Duplicate prepared model request")
        self.request_ids.add(request_id)
        self.order.append((started_at, request_id))

    def finish(self):
        return _export_prepared(
            self.trial,
            self.records_dir,
            self.output,
            self.prepared,
            self.order,
        )


def export_cua_trajectories(records_dir: Path, output: Path) -> dict:
    """Export finalized evidence; each manifest-owned request is read once."""
    manifest = json.loads((records_dir / "manifest.json").read_text())
    with CuaTrajectoryExporter(manifest["trial"], records_dir, output) as exporter:
        for request_id in manifest["request_ids"]:
            UUID(request_id)
            record = read_record(records_dir / (request_id + ".json"))
            if record["request_id"] != request_id:
                raise ValueError(
                    "Model conversation export scope differs from its manifest"
                )
            exporter.add(record)
            del record
        return exporter.finish()


def _export_prepared(trial, records_dir, output, prepared, order):
    actors = _actor_sessions(records_dir / "participant-sessions")
    groups, summaries = {}, {}
    excluded = []
    for _, request_id in sorted(order):
        record = read_record(prepared / (request_id + ".json"))
        role = record["principal"]
        session = record["session"]
        if role == "agent":
            actor_id, destination = None, "agent.jsonl"
        elif role.startswith("actor:"):
            if (role, session) not in actors:
                raise ValueError(
                    "Actor request has no matching session ownership receipt"
                )
            actor_id = actors[(role, session)]
            destination = "actors/" + str(UUID(session)) + ".jsonl"
        elif role == "judge":
            actor_id, destination = None, "judge.jsonl"
        else:
            raise ValueError("Unknown model principal in trajectory export")
        conversation = record["conversation"]
        if conversation is None:
            excluded.append({"request_id": request_id, "reason": "no_provider_request"})
            continue
        messages, tools, response, usage = conversation
        key = (role, session, record["model"])
        store = groups.setdefault(key, TrajectoryStore())
        candidates = [
            item
            for item in store.agents
            # Match the pinned cc-tito CUA semantics: role/content/reasoning
            # are compared through AgentTrajectory.matches_prefix(), which
            # normalizes string vs. multimodal-list presentation. A sample has
            # one tool registry, so a changed provider contract starts a new
            # sample. In particular a tool-less compaction request must not
            # replace the preceding task trajectory and mask all its replies.
            # Keep LifeWorld's
            # chronological strict-growth guard so retries and same-length
            # branches remain separate samples rather than overwriting an
            # already exported response.
            if item.messages
            and item.tools == tools
            and len(item.messages) < len(messages)
            and _matches_cua_prefix(item, messages)
            and summaries[item.agent_id]["finished_at"] <= record["started_at"]
        ]
        agent = candidates[0] if len(candidates) == 1 else None
        if agent is None:
            agent = store.find_or_create_agent(
                messages,
                tools,
                agent_id=str(
                    uuid5(
                        NAMESPACE_URL,
                        trial + ":" + role + ":" + session + ":" + request_id,
                    )
                ),
                force_new_agent=True,
            )
            agent.create_time = _stamp(record["started_at"])
            summaries[agent.agent_id] = {
                "principal": role,
                "actor_id": actor_id,
                "session_id": session,
                "model": record["model"],
                "file": destination,
                "requests": [],
                "finished_at": record["started_at"],
            }
        agent.messages = deepcopy(messages)
        agent.pending_response = deepcopy(response)
        agent.update_time = _stamp(record.get("finished_at", record["started_at"]))
        if usage is not None:
            agent.token_usage_list.append(usage)
        summary = summaries[agent.agent_id]
        summary["finished_at"] = record.get("finished_at", record["started_at"])
        summary["requests"].append(
            {
                "id": request_id,
                "state": record["state"],
                "usage_known": usage is not None,
            }
        )
    by_file = {}
    for store in groups.values():
        for agent in store.agents:
            entry = summaries[agent.agent_id]
            by_file.setdefault(entry["file"], []).append(agent)
    output.mkdir(parents=True, exist_ok=True)
    files = []
    for filename, agents in sorted(by_file.items()):
        target = output / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = target.with_suffix(".pending")
        digest = hashlib.sha256()
        # Encode incrementally so screenshot-rich conversations do not require
        # a second whole-file string and bytes allocation in the collector.
        with pending.open("wb") as stream:
            for agent in agents:
                row = _export_row(agent, summaries[agent.agent_id])
                for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(row):
                    data = chunk.encode()
                    stream.write(data)
                    digest.update(data)
                stream.write(b"\n")
                digest.update(b"\n")
        pending.replace(target)
        files.append(
            {
                "path": filename,
                "conversations": len(agents),
                "sha256": digest.hexdigest(),
            }
        )
    result = {
        "trial": trial,
        "source": "cc-tito-trajectory",
        "files": files,
        "conversations": summaries,
        "excluded_requests": excluded,
    }
    pending = output / "manifest.pending"
    pending.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    pending.replace(output / "manifest.json")
    return result


def _export_row(agent, entry):
    row = agent.to_jsonl_dict()
    row["metadata"].update(
        principal=entry["principal"],
        actor_id=entry["actor_id"],
        session_id=entry["session_id"],
        model=entry["model"],
        request_ids=[r["id"] for r in entry["requests"]],
        usage_complete=_usage_complete(entry["requests"]),
        finish_time=_stamp(entry["finished_at"]),
    )
    if not _usage_complete(entry["requests"]):
        for field in ("total_prompt_tokens", "total_completion_tokens", "total_tokens"):
            row["metadata"][field] = None
    return row
