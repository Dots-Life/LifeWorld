"""LifeWorld ports for settling a Trial by session quiescence (I-17).

Mixed into :class:`LifeWorldCuaEnvironment`. Every read here is either a pure
Engine read (``GET /quiescence``) or a read-only guest census; nothing starts
guest work in the agent cgroups or advances World time.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from harbor.models.trial.outcome import WorldEngineFaultError

_OUTCOMES = frozenset({"continue", "acknowledge", "no_reply", "deferred"})
_HEARTBEAT_MAX_CHARS = 600
_HEARTBEAT_DYNAMIC_RE = re.compile(r"\b[0-9a-f]{6,}\b|\d+", re.IGNORECASE)
_HEARTBEAT_SPACE_RE = re.compile(r"\s+")


def _silent_heartbeat_fingerprint(message: str) -> str | None:
    """Return a structural fingerprint for short, non-question status messages.

    Messages containing a question mark or exceeding ``_HEARTBEAT_MAX_CHARS``
    return ``None`` so they are never debounced.
    """
    stripped = message.strip()
    if not stripped or len(stripped) > _HEARTBEAT_MAX_CHARS:
        return None
    if "?" in stripped or "？" in stripped:
        return None
    normalized = _HEARTBEAT_DYNAMIC_RE.sub("#", stripped.lower())
    normalized = _HEARTBEAT_SPACE_RE.sub(" ", normalized).strip()
    return normalized or None


def _parse_iso_ns(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp()) * 1_000_000_000


def _parse_iso_ns_precise(value: str) -> int | None:
    """Parse ``...T..:..:..[.fffffffff]+00:00`` exactly to nanoseconds."""
    try:
        head, _, rest = value.partition(".")
        if not rest:
            return _parse_iso_ns(value)
        digits = ""
        for char in rest:
            if not char.isdigit():
                break
            digits += char
        zone = rest[len(digits):]
        seconds = int(datetime.fromisoformat(head + zone).timestamp())
        return seconds * 1_000_000_000 + int((digits + "000000000")[:9])
    except ValueError:
        return None


class SessionQuiescenceMixin:
    """Controller ports consumed by ``harbor_cua.quiescence_controller``."""

    _quiescence_controller = None
    _quiescence_receipt: dict | None = None
    _quiescence_controller_pids: dict[int, int | None] | None = None
    _quiescence_ephemeral_pids: set[int] | None = None
    _quiescence_background: set | None = None
    _quiescence_last_world_ns: int | None = None

    # ------------------------------------------------------------ settings

    def session_completion(self) -> str:
        """``marker`` (default, historical) or ``quiescence`` for this Trial."""
        from harbor_cua.quiescence import resolve_completion

        return resolve_completion(getattr(self, "_task_completion", None))

    def bind_quiescence_controller(self, controller) -> None:
        self._quiescence_controller = controller
        self._quiescence_background = set()

    def retain_background_wait(self, task) -> None:
        background = self._quiescence_background
        if background is None or task.done():
            return
        background.add(task)
        task.add_done_callback(background.discard)

    def quiescence_deadline_ns(self) -> int | None:
        deadline = getattr(self, "_world_deadline_at", None)
        return _parse_iso_ns(deadline) if deadline else None

    def quiescence_world_now_ns(self) -> int | None:
        return self._quiescence_last_world_ns

    async def native_session_started(self, harness, native_id, *, resumed):
        """Capture rule-R1 identities before the agent's first input.

        Only when quiescence is in use (acting or shadow); otherwise no guest
        read happens and behaviour is byte-for-byte the historical one.
        """
        del native_id, resumed
        self._quiescence_harness = harness
        from harbor_cua.quiescence import shadow_enabled

        # A harness may confirm its session more than once (Claude Code also
        # notifies when the SDK confirms its identity during the first turn).
        # Only the first notification precedes the agent's first input, so a
        # repeat must not re-capture: that census could include agent work.
        if getattr(self, "_quiescence_baseline_requested", False):
            return
        self._quiescence_baseline_requested = True
        if self.session_completion() == "quiescence" or shadow_enabled():
            await self.capture_quiescence_baseline()

    # -------------------------------------------------------- condition 2

    async def resolve_user_turn_outcome(self, message):
        """Simulator reply plus its structured, agent-invisible outcome."""
        if self._kwargs.get("user_mode") != "simulator":
            raise RuntimeError("interim delivery requires simulator user mode")
        if not isinstance(message, str):
            raise ValueError("interim delivery must be text")
        from harbor_cua.explicit_turn import is_silent_delivery

        if is_silent_delivery(message):
            return None, "no_reply"

        fp = _silent_heartbeat_fingerprint(message)
        last_fp = getattr(self, "_last_silent_delivery_fingerprint", None)
        if fp is not None and fp == last_fp:
            from .environment import _append_jsonl

            _append_jsonl(
                self.trial_paths.agent_dir / "phase-deliveries.jsonl",
                {
                    "delivery": message,
                    "read_state": "READ_SILENT",
                    "reply": None,
                    "asked_count": None,
                    "outcome": "no_reply",
                    "debounced": True,
                },
            )
            return None, "no_reply"

        from harbor_cua.user_interaction import current_user_request_id

        if self._native is None:
            raise RuntimeError("user interaction requires the native time owner")
        from uuid import uuid4

        async with self._native.clock.operation("user-interaction:" + uuid4().hex):
            result = await self._engine.request_privileged(
                "POST",
                "/phase_delivery",
                body={
                    "message": message,
                    "request_id": current_user_request_id(),
                    "classify": True,
                },
                timeout_sec=180,
            )
        if (
            not isinstance(result, dict)
            or set(result) != {"reply", "asked_count", "outcome"}
            or not isinstance(result["reply"], str)
            or result["outcome"] not in _OUTCOMES
            # ``deferred`` (the user scheduled its own follow-up) may be
            # silent or carry words; every other outcome is exact.
            or (
                result["outcome"] != "deferred"
                and (result["outcome"] == "no_reply") != (not result["reply"].strip())
            )
        ):
            raise WorldEngineFaultError(
                "World returned an invalid classified phase-delivery receipt",
                code="phase_delivery_receipt_invalid",
                phase="agent_message_delivery",
            )
        reply = result["reply"].strip() or None
        if result["outcome"] == "no_reply" and reply is None and fp is not None:
            self._last_silent_delivery_fingerprint = fp
        else:
            self._last_silent_delivery_fingerprint = None
        from .environment import _append_jsonl

        _append_jsonl(
            self.trial_paths.agent_dir / "phase-deliveries.jsonl",
            {
                "delivery": message,
                "read_state": "REPLIED" if reply else "READ_SILENT",
                "reply": reply,
                "asked_count": result["asked_count"],
                "outcome": result["outcome"],
            },
        )
        return reply, result["outcome"]

    # -------------------------------------------------------- condition 3

    async def quiescence_world(self) -> dict:
        deadline = getattr(self, "_world_deadline_at", None)
        from urllib.parse import quote

        path = "/quiescence" + (
            "?deadline=" + quote(deadline, safe="") if deadline else ""
        )
        return await self._engine.request_privileged("GET", path, timeout_sec=30)

    async def quiescence_world_wait(self, cut: dict) -> dict:
        """Return when the World publishes a newer durable cut."""
        while True:
            payload = await self._engine.request_privileged(
                "GET",
                "/quiescence/wait?event_offset={}&actor_revision={}&wait_seconds=25".format(
                    int(cut["event_offset"]), int(cut["actor_revision"])
                ),
                timeout_sec=40,
            )
            if payload.get("changed") is True:
                return payload

    # -------------------------------------------------------- condition 4

    async def agent_census(self) -> dict:
        if self._native is None:
            raise RuntimeError("agent census requires the native guest")
        census = await self._native.agent_census()
        if type(census.get("world_time_ns")) is int:
            self._quiescence_last_world_ns = census["world_time_ns"]
        return census

    async def agent_exit_wait(self, pids) -> dict:
        if self._native is None:
            raise RuntimeError("agent exit wait requires the native guest")
        return await self._native.agent_exit_wait(pids)

    def register_quiescence_controller_pid(self, pid: int) -> None:
        """Temporarily register a live controller-launched guest PID under R1."""
        if type(pid) is not int or pid <= 0:
            return
        if self._quiescence_ephemeral_pids is None:
            self._quiescence_ephemeral_pids = set()
        self._quiescence_ephemeral_pids.add(pid)

    def unregister_quiescence_controller_pid(self, pid: int) -> None:
        if self._quiescence_ephemeral_pids is not None:
            self._quiescence_ephemeral_pids.discard(pid)

    async def quiescence_controller_processes(self) -> dict:
        """Kernel identities of controller-launched processes (rule R1).

        Captured once, from the first census taken after the native session
        started and before the agent received any input; merged with any
        currently-live ephemeral controller commands (e.g., idle fast-forward).
        """
        if self._quiescence_controller_pids is None:
            raise RuntimeError("controller process baseline was not captured")
        combined = dict(self._quiescence_controller_pids)
        for pid in self._quiescence_ephemeral_pids or ():
            combined.setdefault(pid, None)
        return combined

    async def capture_quiescence_baseline(self) -> None:
        """Record harness-owned processes before the agent's first input."""
        try:
            census = await self.agent_census()
        except Exception as error:  # noqa: BLE001 - leave R1 unavailable
            self._quiescence_baseline_error = f"{type(error).__name__}: {error}"
            return
        if census.get("complete") is not True:
            self._quiescence_baseline_error = "baseline census incomplete"
            return
        self._quiescence_controller_pids = {
            row["pid"]: row.get("start_ticks")
            for row in census.get("processes") or ()
            if row.get("state") != "Z"
        }
        from .environment import _atomic_write_json

        _atomic_write_json(
            self.trial_paths.agent_dir / "quiescence-baseline.json",
            {
                "captured_at": datetime.now(UTC).isoformat(),
                "world_time_ns": census.get("world_time_ns"),
                "processes": census.get("processes"),
                "scopes": census.get("scopes"),
            },
        )

    async def harness_schedules(self) -> dict:
        from harbor_cua.native_schedule_ledger import harness_schedule_ledger

        return await asyncio.to_thread(
            harness_schedule_ledger,
            self.trial_paths.agent_dir,
            self._quiescence_last_world_ns,
            getattr(self, "_quiescence_harness", None),
        )

    # ------------------------------------------------------- agent activity

    def agent_turn_activity(self, final_text: str) -> dict:
        """Tool calls and last activity of the turn that produced ``final_text``.

        Read from the harness-neutral ``agent-observations.jsonl``. The turn is
        the suffix after the last ``user_message``. If that suffix does not yet
        end with an ``assistant_message`` equal to ``final_text`` the stream is
        lagging and the answer is unknown (``tool_calls`` is ``None``).
        """
        path = self.trial_paths.agent_dir / "agent-observations.jsonl"
        rows = []
        try:
            with path.open("rb") as stream:
                for raw in stream:
                    if raw.endswith(b"\n"):
                        rows.append(json.loads(raw))
        except (OSError, ValueError):
            return {"tool_calls": None, "last_activity_world_ns": None}
        last_activity = None
        for row in rows:
            if row.get("kind") in {"tool_call", "tool_result", "assistant_message"}:
                last_activity = row.get("observed_at")
        start = max(
            (i for i, row in enumerate(rows) if row.get("kind") == "user_message"),
            default=-1,
        )
        turn = rows[start + 1 :]
        texts = [
            (row.get("data") or {}).get("text", "")
            for row in turn
            if row.get("kind") == "assistant_message"
        ]
        caught_up = bool(texts) and texts[-1].strip() == (final_text or "").strip()
        return {
            "tool_calls": sum(row.get("kind") == "tool_call" for row in turn)
            if caught_up
            else None,
            "last_activity_world_ns": _parse_iso_ns_precise(last_activity)
            if last_activity
            else None,
        }

    # ----------------------------------------------------------- settling

    async def record_session_quiescent(self, receipt: dict) -> None:
        """Commit a normal completion whose outcome is ``session_quiescent``.

        Uses the same synchronous terminal fence as an agent ``[DONE]``
        (receipt + final delivery in one controller coroutine), so the world
        deadline watcher cannot interleave, and the model-cancellation receipt
        stays bound to an agent-owned terminal. The difference is recorded in
        ``settlement_reason`` and in ``quiescence.json``.
        """
        from harbor.trial.agent_final_message import deliver_agent_final_message

        from .environment import _atomic_write_json

        final = receipt["decision"].get("final_message")
        if not isinstance(final, str) or not final.strip():
            raise ValueError("session quiescence requires the delivered final text")
        self._quiescence_receipt = receipt
        _atomic_write_json(self.trial_paths.trial_dir / "quiescence.json", receipt)
        _atomic_write_json(
            self.trial_paths.agent_dir / "agent-termination.json",
            {
                "action": "DONE",
                "source": "agent",
                "settlement_reason": "session_quiescent",
                "settled_at": receipt["settled_at"],
                "agent_last_activity_world_time_ns": receipt.get(
                    "agent_last_activity_world_time_ns"
                ),
                "agent_last_activity_host_time": receipt.get(
                    "agent_last_activity_host_time"
                ),
                "recorded_at": datetime.now(UTC).isoformat(),
            },
        )
        self._agent_terminal_action = "DONE"
        deliver_agent_final_message(
            self.trial_paths.agent_dir / "agent-final-message.jsonl", final
        )

    def quiescence_settlement(self) -> dict | None:
        return self._quiescence_receipt


def read_quiescence_receipt(trial_dir: Path) -> dict | None:
    path = Path(trial_dir) / "quiescence.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None

