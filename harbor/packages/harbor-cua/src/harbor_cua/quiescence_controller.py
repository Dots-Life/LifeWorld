"""Event-driven evaluation of session quiescence for one native conversation.

The controller is consulted only at event points:

* an agent turn ended and its delivery was judged by the user simulator;
* a World cut changed (Engine long-poll on a new durable cut);
* a watched agent process exited (guest pidfd wait);
* a harness schedule fired / was cancelled (native input or ledger change);
* an outbox message was delivered (native input).

Each evaluation reads the four sources once. It never polls on a timer, never
starts guest work in the agent cgroups and never wakes a guest timer; the
guest census is a read of cgroupfs/procfs from the root process channel.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harbor_cua import quiescence as q


@dataclass
class Activity:
    """Agent work-time, recorded independently of settlement."""

    world_ns: int | None = None
    host_at: str | None = None
    source: str | None = None

    def mark(self, world_ns, source):
        if type(world_ns) is int and (self.world_ns is None or world_ns >= self.world_ns):
            self.world_ns = world_ns
        self.host_at = q.now_iso()
        self.source = source

    def as_dict(self):
        return {
            "agent_last_activity_world_time_ns": self.world_ns,
            "agent_last_activity_host_time": self.host_at,
            "agent_last_activity_source": self.source,
        }


@dataclass
class QuiescenceController:
    environment: Any
    session: Any
    logs_dir: Path
    mode: str  # "quiescence" | "shadow"
    harness: str
    ledger: q.DialogueLedger = field(default_factory=q.DialogueLedger)
    activity: Activity = field(default_factory=Activity)
    evaluations: int = 0
    last: dict | None = None
    _turn_ended: bool = False
    _delivered: bool = False

    @property
    def acting(self) -> bool:
        return self.mode == "quiescence"

    # -------------------------------------------------------- event intake

    def agent_turn_started(self):
        self._turn_ended = False
        self._delivered = False

    def agent_turn_ended(self, result, *, world_ns=None):
        self._turn_ended = True
        probe = getattr(self.environment, "agent_turn_activity", None)
        observed = None
        if callable(probe):
            try:
                observed = probe(result.message or "")["last_activity_world_ns"]
            except Exception:  # noqa: BLE001 - activity is evidence only
                observed = None
        self.activity.mark(observed if observed is not None else world_ns, "agent_turn")

    def delivery_judged(self, result, outcome, *, had_tool_calls):
        self._delivered = True
        self.ledger.record_delivery(
            result.turn_id, result.message or "", outcome, had_tool_calls=had_tool_calls
        )

    def marker_turn(self, result):
        self._delivered = True
        self.ledger.last_outcome = None
        self.ledger.last_turn_id = result.turn_id

    # ---------------------------------------------------------- evaluation

    async def _read(self, name, call):
        """Transient failures are not a verdict: map them to ``None``."""
        try:
            return await call()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - evidence, not control
            return {"status": "unavailable", "error": f"{type(error).__name__}: {error}"}

    async def evaluate(self, point: str) -> dict:
        env = self.environment
        started = q.perf_ns()
        world = await self._read("world", env.quiescence_world)
        world_ns = env.quiescence_world_now_ns()
        census = await self._read("census", env.agent_census)
        schedules = await self._read("schedules", env.harness_schedules)
        controller = await self._read(
            "controller", env.quiescence_controller_processes
        )
        if not isinstance(controller, dict) or "status" in controller:
            census = {"complete": False, "reason": "controller identities unavailable"}
            controller = {}
        pending = getattr(self.session, "has_pending_native_inputs", None)
        inbox = getattr(self.session, "inbox", None)
        pending_inputs = bool(pending) or bool(inbox is not None and inbox.pending)
        checks = [
            q.check_turn_ended(
                turn_ended=self._turn_ended,
                delivered=self._delivered,
                pending_native_inputs=pending_inputs,
            ),
            q.check_user_done(self.ledger),
            q.check_world_silent(world),
            q.check_no_wakeup(
                census=census,
                harness=self.harness,
                controller=controller,
                schedules=schedules,
                deadline_world_ns=env.quiescence_deadline_ns(),
                now_world_ns=world_ns,
            ),
        ]
        decision = q.decide(checks)
        self.evaluations += 1
        record = {
            "schema_id": q.SCHEMA_ID,
            "mode": self.mode,
            "point": point,
            "evaluation": self.evaluations,
            "session_id": getattr(self.session, "session_id", None),
            "host_observed_at": q.now_iso(),
            "world_time_ns": world_ns,
            "controller_cost_ns": q.perf_ns() - started,
            **self.activity.as_dict(),
            **decision,
        }
        self.last = record
        if self.mode == "shadow":
            q.append_jsonl(self.logs_dir / "shadow-quiescence.jsonl", record)
        else:
            q.append_jsonl(self.logs_dir / "quiescence-evaluations.jsonl", record)
        return record

    # ------------------------------------------------------------- waiting

    async def wait_for_event(self, record) -> str:
        """Wait for the first event that can change a blocking verdict.

        Returns a label for the event. The caller races this against native
        input on the session, so agent activity always wins.
        """
        env = self.environment
        waits = {}
        world = next(
            (c for c in record["checks"] if c["name"] == "world_silent"), None
        )
        cut = (world or {}).get("evidence", {}).get("cut")
        if isinstance(cut, dict):
            waits["world_cut"] = asyncio.create_task(env.quiescence_world_wait(cut))
        pids = [
            row["pid"]
            for row in record["blockers"]
            if row.get("kind") == "agent_process" and type(row.get("pid")) is int
        ]
        if pids:
            waits["agent_exit"] = asyncio.create_task(env.agent_exit_wait(pids))
        if not waits:
            # Nothing observable can change the verdict except agent input or
            # the world deadline, both owned by the caller.
            waits["idle"] = asyncio.create_task(asyncio.Event().wait())
        try:
            done, _ = await asyncio.wait(
                waits.values(), return_when=asyncio.FIRST_COMPLETED
            )
            for name, task in waits.items():
                if task in done:
                    error = task.exception()
                    return name if error is None else name + ":error"
            return "unknown"
        finally:
            for name, task in waits.items():
                if name == "agent_exit":
                    # A guest exit-wait cannot be withdrawn without orphaning
                    # its reply; let it complete in the background.
                    env.retain_background_wait(task)
                elif not task.done():
                    task.cancel()

    def record_unsettled(self, reason: str) -> None:
        """Work-time evidence when the session ended without quiescence.

        Written for every ending other than ``session_quiescent`` (marker,
        world/real deadline, failure, cancellation), so work-time statistics
        do not depend on when the Trial was settled.
        """
        q.write_json(
            self.logs_dir / "session-activity.json",
            {
                "schema_id": "lifeworld.session-activity",
                "mode": self.mode,
                "settlement_reason": reason,
                "settled_at": q.now_iso(),
                "evaluations": self.evaluations,
                **self.activity.as_dict(),
                "last_evaluation": self.last,
            },
        )

    # ------------------------------------------------------------ settling

    async def settle(self, record) -> None:
        receipt = {
            "schema_id": "lifeworld.quiescence-settlement",
            "settlement_reason": "session_quiescent",
            "settled_at": q.now_iso(),
            "settled_at_world_time_ns": record.get("world_time_ns"),
            "evaluations": self.evaluations,
            **self.activity.as_dict(),
            "decision": {**record, "final_message": self.ledger.last_agent_text},
        }
        q.write_json(self.logs_dir / "quiescence.json", receipt)
        await self.environment.record_session_quiescent(receipt)
