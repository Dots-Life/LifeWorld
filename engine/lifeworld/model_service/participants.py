"""Authenticated native participant sessions on the trusted controller.

The controller runs the harness, never application operations. The Engine
delivers tool results through this RPC port after committing on its owner thread.
Transport replay is idempotent; a lost native session fails closed, never replays
an uncertain model turn. Model inference still passes through the normal gateway.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request

from .dump import identity_for_token, state_root, write_json


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def scope_of(identity):
    """The persisted Trial scope, without the per-provisioning binding."""
    return {key: identity[key] for key in ("trial", "principal", "model")}


class ParticipantSessions:
    def __init__(self, root, *, factory=None):
        self.root = Path(root)
        self.factory = factory
        self.sessions = {}
        self.closed_owners = set()
        self.turns = {}
        self.lock = asyncio.Lock()

    def model_settings(self, identity):
        from .configuration import model_digest, native_model_settings

        root = self.root.parent
        from .registry import registered_snapshot

        snapshot = registered_snapshot(root)
        models = snapshot["models"]
        matches = [row for row in models if row["model_name"] == identity["model"]]
        if len(matches) != 1:
            raise ValueError("participant model is not uniquely registered")
        model = matches[0]
        checked = snapshot["availability"].get(identity["model"], {})
        current_digest = model_digest(model)
        if checked.get("digest") != current_digest or "anthropic" not in checked.get(
            "protocols", []
        ):
            raise ValueError("participant model lacks current Anthropic preflight")
        return native_model_settings(model)

    async def begin(self, identity, token, body):
        if (
            set(body)
            != {"actor_id", "turn_id", "system", "tools", "input", "timeout_sec"}
            or not all(
                isinstance(body[k], str) and body[k]
                for k in ("actor_id", "turn_id", "system", "input")
            )
            or not isinstance(body["tools"], list)
            or (
                body["timeout_sec"] is not None
                and (type(body["timeout_sec"]) is not int or body["timeout_sec"] <= 0)
            )
        ):
            raise HTTPException(400, "invalid participant turn")
        import re

        names = set()
        for tool in body["tools"]:
            if (
                not isinstance(tool, dict)
                or set(tool) != {"name", "description", "input_schema"}
                or not isinstance(tool["name"], str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool["name"])
                or tool["name"] in names
                or not isinstance(tool["description"], str)
                or not isinstance(tool["input_schema"], dict)
            ):
                raise HTTPException(400, "invalid participant tool definition")
            names.add(tool["name"])
        from uuid import UUID

        try:
            UUID(body["turn_id"])
        except ValueError:
            raise HTTPException(400, "turn_id must be a UUID") from None
        owner = digest(identity)
        if (
            owner in self.closed_owners
            or (self.root / owner / "closed.json").exists()
            or (self.root.parent / "participant-archives" / (owner + ".json")).exists()
        ):
            # A turn that reaches a retired owner (the Trial controller closed
            # its participants when the agent ended) is a cancellation by that
            # controller, not a model failure (v3.6 I-13). The structured form
            # lets the Engine settle it as ``actor_trial_cancelled``.
            raise HTTPException(
                409,
                {
                    "code": "participant_turn_closed",
                    "status": "cancelled",
                    "error": {
                        "code": "actor_trial_cancelled",
                        "message": "participant owner has been closed",
                    },
                },
            )
        key = digest([identity, body["actor_id"]])
        turn_key = (owner, body["turn_id"])
        fingerprint = digest(body)
        from .human_participant import is_human

        human = is_human(self.root.parent, identity, body["actor_id"])
        timeout_sec = body["timeout_sec"]
        if human:
            configured = os.environ.get("LIFEWORLD_HUMAN_WAIT_TIMEOUT_SEC", "")
            try:
                human_timeout = int(configured)
            except ValueError:
                human_timeout = 0
            if human_timeout == 0 and configured.strip() == "0":
                timeout_sec = None
            elif human_timeout > 0:
                timeout_sec = (
                    human_timeout
                    if timeout_sec is None
                    else max(timeout_sec, human_timeout)
                )

        async with self.lock:
            existing = self.turns.get(turn_key)
            path = self.root / owner / "turns" / (body["turn_id"] + ".json")
            if existing is None and path.exists():
                saved = json.loads(path.read_text())
                if saved["fingerprint"] != fingerprint:
                    raise HTTPException(
                        409, "turn identity was reused with different input"
                    )
                if saved["status"] not in {"completed", "failed", "cancelled"}:
                    raise HTTPException(
                        409,
                        "native participant interrupted; uncertain turn cannot be replayed",
                    )
                return saved["public"]
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise HTTPException(
                        409, "turn identity was reused with different input"
                    )
                return self.public(existing)
            model_settings = None if human else self.model_settings(identity)
            profile = digest(
                [
                    "human" if human else body["system"],
                    body["tools"],
                    model_settings,
                ]
            )
            session = self.sessions.get(key)
            if session is not None and session["profile"] != profile:
                raise HTTPException(
                    409,
                    "participant identity cannot change its tools, system policy or model settings",
                )
            if session is not None and session["busy"]:
                raise HTTPException(409, "participant already has an active turn")
            if session is None:
                root = self.root / owner / "sessions" / key
                if (root / "identity.json").exists():
                    raise HTTPException(
                        409,
                        "native participant session was lost; restart the trial explicitly",
                    )
                session = {
                    "session_id": str(uuid4()),
                    "profile": profile,
                    "queue": asyncio.Queue(),
                    "busy": False,
                    "owner": owner,
                    "root": root,
                    "model_settings": model_settings,
                }
                root.mkdir(parents=True, exist_ok=True, mode=0o700)
                write_json(
                    root / "identity.json",
                    {
                        "session_id": session["session_id"],
                        "actor_id": body["actor_id"],
                        "profile": profile,
                        "model_settings": model_settings,
                    },
                )
                self.sessions[key] = session
                session["task"] = asyncio.create_task(
                    self.run_session(session, identity, token, body)
                )
            turn = {
                "fingerprint": fingerprint,
                "path": path,
                "id": body["turn_id"],
                "owner": owner,
                "session": session,
                "status": "running",
                "calls": {},
                "changed": asyncio.Event(),
                "result": None,
                "error": None,
                "started_at": time.time(),
                "timeout_sec": timeout_sec,
                "trial": identity["trial"],
            }
            self.turns[turn_key] = turn
            write_json(self.root / owner / "scope.json", scope_of(identity))
            session["busy"] = True
            self.save(turn)
            turn["expiry"] = asyncio.create_task(self.expire(turn))
            session["queue"].put_nowait((turn, body["input"]))
            return self.public(turn)

    def public(self, turn):
        return {
            "turn_id": turn["id"],
            "status": turn["status"],
            "calls": [
                row["request"]
                for row in turn["calls"].values()
                if row["result"] is None
            ],
            "result": turn["result"],
            "error": turn["error"],
        }

    def save(self, turn):
        write_json(
            turn["path"],
            {
                "fingerprint": turn["fingerprint"],
                "status": turn["status"],
                "started_at": turn["started_at"],
                "timeout_sec": turn["timeout_sec"],
                "updated_at": time.time(),
                "terminal_at": turn.get("terminal_at"),
                "public": self.public(turn),
                "calls": [
                    {
                        "request": c["request"],
                        "result": c["result"],
                        **(
                            {"committed_after_close": True}
                            if c.get("committed_after_close")
                            else {}
                        ),
                    }
                    for c in turn["calls"].values()
                ],
            },
        )
        turn["changed"].set()

    def terminate(self, turn, *, status, code, message):
        if turn["status"] != "running":
            return
        turn["status"] = status
        turn["terminal_at"] = time.time()
        turn["error"] = {"code": code, "message": message}
        self.save(turn)
        turn["session"]["busy"] = True
        turn["session"]["task"].cancel()

    def enforce_trial_budget(self, turn):
        from .participant_budget import read_budget

        budget = read_budget(self.root.parent, turn["trial"])
        deadline = budget["deadline_at"] if budget else None
        if deadline is not None and time.time() >= deadline:
            self.terminate(
                turn,
                status="cancelled",
                code="actor_trial_cancelled",
                message="participant retired at its controller-owned Trial deadline",
            )
        return deadline

    async def expire(self, turn):
        # Re-read the controller phase budget: opening uses before_agent's
        # existing limit, and execution uses the exact main-Agent wall budget.
        # The per-turn limit remains an independent upper bound, not a progress
        # watchdog that can kill a healthy 32k-token inference after 180 seconds.
        started = asyncio.get_running_loop().time()
        while turn["status"] == "running":
            deadline = self.enforce_trial_budget(turn)
            if turn["status"] != "running":
                return
            left = (
                None
                if turn["timeout_sec"] is None
                else turn["timeout_sec"] - (asyncio.get_running_loop().time() - started)
            )
            if left is not None and left <= 0:
                self.terminate(
                    turn,
                    status="failed",
                    code="human_input_timeout"
                    if "human" in turn["session"]
                    else "actor_harness_timeout",
                    message=f"participant turn exceeded {turn['timeout_sec']} seconds",
                )
                return
            waits = [1.0]
            if left is not None:
                waits.append(left)
            if deadline is not None:
                waits.append(max(0, deadline - time.time()))
            await asyncio.sleep(min(waits))

    def cancel(self, identity, turn_id):
        turn = self.owned_turn(identity, turn_id)
        self.terminate(
            turn,
            status="cancelled",
            code="actor_harness_cancelled",
            message="participant turn cancelled by its Engine owner",
        )
        turn["expiry"].cancel()
        return self.public(turn)

    async def run_session(self, session, identity, token, first):
        async def execute(turn_id, native_id, name, arguments):
            turn = self.turns[(session["owner"], turn_id)]
            self.enforce_trial_budget(turn)
            call_id = digest([turn_id, native_id])
            request = {
                "call_id": call_id,
                "native_id": native_id,
                "name": name,
                "arguments": arguments,
            }
            if turn["status"] != "running":
                raise RuntimeError("retired participant turn cannot issue new tools")
            if call_id in turn["calls"]:
                row = turn["calls"][call_id]
                if row["request"] != request:
                    raise RuntimeError(
                        "native tool identity was reused with different arguments"
                    )
            else:
                row = {
                    "request": request,
                    "result": None,
                    "future": asyncio.get_running_loop().create_future(),
                }
                turn["calls"][call_id] = row
                self.save(turn)
            return await asyncio.shield(row["future"])

        try:
            from .human_participant import HumanParticipant, is_human

            human = is_human(self.root.parent, identity, first["actor_id"])
            if human:
                factory = HumanParticipant
            elif self.factory is None:
                from harbor_cua.engine_participant import EngineParticipant

                factory = EngineParticipant
            else:
                factory = self.factory
            async with factory(
                session_id=session["session_id"],
                root=session["root"],
                system=first["system"],
                definitions=first["tools"],
                model=identity["model"],
                base_url=""
                if human
                else os.environ["LIFEWORLD_MODEL_BASE_URL"]
                .rstrip("/")
                .removesuffix("/v1"),
                token=token,
                execute=execute,
                actor_id=first["actor_id"],
                model_settings=session["model_settings"],
                cli_path=os.environ.get("LIFEWORLD_PARTICIPANT_CLAUDE"),
            ) as harness:
                if human:
                    session["human"] = harness
                while True:
                    turn, text = await session["queue"].get()
                    self.enforce_trial_budget(turn)
                    if turn["status"] != "running":
                        continue

                    async def record(kind, value, *, turn_id=turn["id"]):
                        path = session["root"] / "native.jsonl"
                        with path.open("a") as stream:
                            stream.write(
                                json.dumps(
                                    {
                                        "turn_id": turn_id,
                                        "recorded_at": time.time(),
                                        "kind": kind,
                                        "data": value,
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n"
                            )

                    result = await harness.turn(turn["id"], text, record=record)
                    self.enforce_trial_budget(turn)
                    if turn["status"] != "running":
                        break
                    turn["result"] = result
                    turn["status"] = "completed"
                    turn["expiry"].cancel()
                    session["busy"] = False
                    self.save(turn)
        except BaseException as error:
            for turn in self.turns.values():
                if turn["session"] is session:
                    turn["expiry"].cancel()
                    if turn["status"] == "running":
                        turn["status"] = (
                            "cancelled"
                            if isinstance(error, asyncio.CancelledError)
                            else "failed"
                        )
                        turn["error"] = {
                            "code": "actor_harness_failed",
                            "message": str(error)[:1000] or type(error).__name__,
                        }
                        self.save(turn)
                    for call in turn["calls"].values():
                        if not call["future"].done():
                            call["future"].cancel()
            # Keep the failed identity closed. It must not silently become a new
            # conversation with old or partially committed world state.
            session["busy"] = True
            if isinstance(error, asyncio.CancelledError):
                raise

    def owned_turn(self, identity, turn_id):
        turn = self.turns.get((digest(identity), turn_id))
        if turn is None:
            raise HTTPException(404, "participant turn not found")
        return turn

    async def poll(self, identity, turn_id):
        turn = self.owned_turn(identity, turn_id)
        self.enforce_trial_budget(turn)
        turn["changed"].clear()
        public = self.public(turn)
        if public["status"] == "running" and not public["calls"]:
            try:
                await asyncio.wait_for(turn["changed"].wait(), 20)
            except TimeoutError:
                pass
        return self.public(turn)

    def result(self, identity, turn_id, call_id, result):
        turn = self.owned_turn(identity, turn_id)
        self.enforce_trial_budget(turn)
        call = turn["calls"].get(call_id)
        if call is None:
            raise HTTPException(404, "participant tool call not found")
        if call["result"] is not None:
            if call["result"] != result:
                raise HTTPException(
                    409, "tool result differs from its committed receipt"
                )
        elif turn["status"] != "running":
            # The Engine may finish an admitted atomic operation after timeout.
            # Keep its committed receipt, but never wake the retired harness or
            # allow the caller to execute the rest of a previously polled batch.
            call["result"] = result
            call["committed_after_close"] = True
            self.save(turn)
        else:
            call["result"] = result
            self.save(turn)
            call["future"].set_result(result)
        if call.get("committed_after_close"):
            raise HTTPException(
                409,
                {
                    "code": "participant_turn_closed",
                    "status": turn["status"],
                    "error": turn["error"],
                },
            )
        return {"accepted": True}

    async def close(self, identity=None):
        owners = (
            {s["owner"] for s in self.sessions.values()}
            if identity is None
            else {digest(identity)}
        )
        self.closed_owners.update(owners)
        if identity is not None:
            owner = digest(identity)
            scope = self.root / owner / "scope.json"
            archived = self.root.parent / "participant-archives" / (owner + ".json")
            # Cleanup can precede an owner's first Actor turn. Persist that
            # terminal scope too, so a late Engine request cannot start new
            # inference during teardown or after a service restart.
            if not scope.exists() and not archived.exists():
                write_json(scope, scope_of(identity))
        requested_at = {owner: time.time() for owner in owners}
        controlled = set() if identity is None else {digest(identity)}
        controlled.update(
            turn["owner"]
            for turn in self.turns.values()
            if (turn.get("error") or {}).get("code") == "actor_trial_cancelled"
        )
        for turn in self.turns.values():
            if turn["owner"] in owners:
                controller_owned = turn["owner"] in controlled
                self.terminate(
                    turn,
                    status="cancelled",
                    code="actor_trial_cancelled"
                    if controller_owned
                    else "actor_harness_cancelled",
                    message="participant retired by its Trial controller"
                    if controller_owned
                    else "participant service stopped",
                )
                if (turn.get("error") or {}).get("code") == "actor_trial_cancelled":
                    owner = turn["owner"]
                    requested_at[owner] = min(requested_at[owner], turn["terminal_at"])
        tasks = [
            s["task"]
            for s in self.sessions.values()
            if identity is None or s["owner"] == digest(identity)
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            completed, pending = await asyncio.wait(tasks, timeout=30)
            if pending:
                raise HTTPException(
                    503, "participant cancellation did not join within 30 seconds"
                )
            for task in completed:
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
        for owner in owners:
            if (self.root / owner / "scope.json").exists():
                closed = self.root / owner / "closed.json"
                # A repeated cleanup may not move the cancellation boundary
                # forward and disown the exact requests it already cancelled.
                if not closed.exists():
                    write_json(
                        closed,
                        {
                            "closed_at": time.time(),
                            "cancellation_requested_at": requested_at[owner],
                            "source": "trial_controller"
                            if owner in controlled
                            else "participant_service_shutdown",
                        },
                    )


def export_participant_evidence(root, trial, output):
    """Copy scoped evidence from a stable local session or its closed archive."""
    import shutil
    from .spool import (
        export_participant_archive,
        participant_evidence_paths,
        participant_guard,
    )

    root, output = Path(root), Path(output)
    owners = {p.parent.name for p in (root / "participants").glob("*/scope.json")}
    owners.update(p.stem for p in (root / "participant-archives").glob("*.json"))
    for owner in sorted(owners):
        with participant_guard(root, owner):
            index = root / "participant-archives" / (owner + ".json")
            if index.exists():
                value = json.loads(index.read_bytes())
                if value["scope"]["trial"] == trial:
                    export_participant_archive(index, output / owner)
                continue
            source = root / "participants" / owner
            scope_path = source / "scope.json"
            if json.loads(scope_path.read_text())["trial"] != trial:
                continue
            for path in participant_evidence_paths(source):
                destination = output / owner / path.relative_to(source)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, destination)


router = APIRouter(prefix="/participants")
_sessions = None


def sessions():
    global _sessions
    if _sessions is None:
        _sessions = ParticipantSessions(state_root() / "participants")
    return _sessions


async def authenticate(request):
    token = request.headers.get("authorization", "").removeprefix("Bearer ")
    try:
        identity = identity_for_token(state_root(), token)
    except (FileNotFoundError, ValueError):
        raise HTTPException(401, "invalid participant credential") from None
    if not identity["principal"].startswith("actor:"):
        raise HTTPException(403, "this identity cannot control participants")
    # The owner is one controller binding, not the Trial name alone. Each
    # provisioning registers fresh credentials, so a preview re-provisioned
    # under the same Trial name after a capacity wait gets a fresh owner
    # instead of inheriting the tombstone its failed setup wrote. Every turn
    # of one provisioning (including late ones after the agent ended) still
    # carries that provisioning's credential and stays closed (v3.6 I-13).
    # Accounting, budgets and evidence remain keyed by the persisted scope.
    binding = hashlib.sha256(token.encode()).hexdigest()
    return {**identity, "binding": binding}, token


async def body(request):
    from .participant_transport import read_rpc_body

    raw = await read_rpc_body(request)
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise TypeError()
        return value
    except (TypeError, ValueError):
        raise HTTPException(400, "participant RPC requires a JSON object") from None


@router.post("/turns")
async def begin(request: Request):
    identity, token = await authenticate(request)
    return await sessions().begin(identity, token, await body(request))


@router.get("/turns/{turn_id}")
async def poll(request: Request, turn_id: str):
    identity, _ = await authenticate(request)
    return await sessions().poll(identity, turn_id)


@router.post("/turns/{turn_id}/calls/{call_id}")
async def result(request: Request, turn_id: str, call_id: str):
    identity, _ = await authenticate(request)
    return sessions().result(identity, turn_id, call_id, await body(request))


@router.delete("/turns/{turn_id}")
async def cancel(request: Request, turn_id: str):
    identity, _ = await authenticate(request)
    return sessions().cancel(identity, turn_id)


@router.delete("/sessions")
async def close(request: Request):
    identity, _ = await authenticate(request)
    await sessions().close(identity)
    return {"closed": True}


def human_sessions(identity):
    return [
        s["human"]
        for s in sessions().sessions.values()
        if s["owner"] == digest(identity) and "human" in s
    ]


@router.get("/human")
async def human_state(request: Request):
    identity, _ = await authenticate(request)
    return {"turns": [h.current for h in human_sessions(identity) if h.current]}


@router.post("/human")
async def human_input(request: Request):
    identity, _ = await authenticate(request)
    command = await body(request)
    for human in human_sessions(identity):
        if human.current and human.current["turn_id"] == command.get("turn_id"):
            return await asyncio.shield(human.submit(command))
    raise HTTPException(409, "人工用户会话尚未就绪")
