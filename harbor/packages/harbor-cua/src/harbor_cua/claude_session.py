"""Native main-session final replies on one live Claude SDK session."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from uuid import UUID, uuid4, uuid5

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    UserMessage,
)

from harbor.agents.installed.base import AgentAPIError, AgentMaxTurnsError
from harbor_cua.native_conversation import (
    NativeTurnResult,
    _record_terminal_result,
)
from harbor_cua.native_input_provenance import record_initial_input
from harbor_cua.native_rpc import NativeProtocolError
from harbor_cua.native_schedule_audit import NativeScheduleAudit
from harbor_cua.user_interaction import record_visible_assistant_message


class ClaudeNativeSession:
    HARNESS = "claude-code"

    def __init__(self, agent, environment):
        self.agent = agent
        self.environment = environment
        self.session_id = agent._native_session_id
        self.inbox = None
        self.pending_inputs = {}
        self.child_sessions = set()
        self.results = set()
        self.result_identity = None
        self.host_echoes = []
        self._turn_init_world_time_ns = None
        self._turn_scheduled_trigger_observed = False
        self._turn_non_schedule_notification = False
        timezone = getattr(environment, "native_world_timezone", None)
        self.schedule_audit = NativeScheduleAudit(
            agent.logs_dir / "native-scheduled-tasks.jsonl",
            self.session_id,
            timezone=timezone() if callable(timezone) else "UTC",
        )

    def message_id(self, source_id):
        return str(uuid5(UUID(self.session_id), source_id))

    async def submit(self, text, identity):
        await self.agent._submit_native(text, identity)

    async def release_turn(self):
        if self.result_identity is not None:
            await self.agent._native_transport.release_result(self.result_identity)
            self.result_identity = None

    async def execute_turn(self, instruction, *, on_activity=None):
        if self.result_identity is not None:
            await self.release_turn()
        if instruction is not None:
            identity = str(uuid4())
            text = self.agent.render_instruction(instruction)
            self.pending_inputs[identity] = text
            record_initial_input(self, identity, text)
            await self.submit(text, identity)
            await self.agent._native_transport.initial_input_sent()
        if self.inbox is not None:
            self.inbox.active.set()
        activity_seen = False
        async for event in self.agent._native_client.receive_messages():
            event_uuid = getattr(event, "uuid", None)
            if event_uuid is None and isinstance(event, SystemMessage):
                event_uuid = event.data.get("uuid")
            world_time_ns = None
            message_world_time_ns = getattr(
                self.agent._native_transport, "message_world_time_ns", None
            )
            if callable(message_world_time_ns) and isinstance(event_uuid, str):
                world_time_ns = message_world_time_ns(event_uuid)
            if isinstance(event, ResultMessage):
                world_time_ns = self.agent._native_transport.result_world_time_ns(
                    event.uuid
                )
            if isinstance(event, SystemMessage) and event.subtype == "init":
                if event.data.get("session_id") in {None, self.session_id}:
                    self._turn_init_world_time_ns = world_time_ns
                    self._turn_scheduled_trigger_observed = False
                    self._turn_non_schedule_notification = False
            if isinstance(event, UserMessage) and getattr(event, "session_id", None) in {
                None,
                self.session_id,
            }:
                origin = getattr(event, "origin", None)
                if isinstance(origin, dict) and origin.get("kind") == "task-notification":
                    if origin.get("subkind") == "scheduled-trigger":
                        self._turn_scheduled_trigger_observed = True
                    else:
                        self._turn_non_schedule_notification = True
                elif (
                    isinstance(event.content, str)
                    and event.content.strip().startswith("<task-notification>")
                    and event.content.strip().endswith("</task-notification>")
                ):
                    self._turn_non_schedule_notification = True
            turn_source = None
            turn_init_world_time_ns = None
            if (
                isinstance(event, ResultMessage)
                and event.session_id == self.session_id
                and event.session_id not in self.child_sessions
            ):
                turn_init_world_time_ns = self._turn_init_world_time_ns
                if self.host_echoes:
                    turn_source = "host_input"
                elif (
                    isinstance(event.origin, dict)
                    and event.origin.get("kind") == "task-notification"
                    and event.origin.get("subkind") == "scheduled-trigger"
                ) or self._turn_scheduled_trigger_observed:
                    turn_source = "native_scheduled_trigger"
                elif self._turn_non_schedule_notification:
                    turn_source = "native_task_notification"
                else:
                    turn_source = "native_session"
            self.schedule_audit.observe(
                event,
                world_time_ns=world_time_ns,
                turn_source=turn_source,
                turn_init_world_time_ns=turn_init_world_time_ns,
            )
            if not activity_seen and (
                isinstance(event, (AssistantMessage, UserMessage, ResultMessage))
                or isinstance(event, SystemMessage)
                and event.subtype == "init"
            ):
                activity_seen = True
                if callable(on_activity):
                    on_activity()
            if isinstance(event, SystemMessage) and event.subtype == "init":
                await self.agent._confirm_native_identity(
                    self.environment, event.data.get("session_id")
                )
            if (
                isinstance(event, AssistantMessage)
                and event.parent_tool_use_id is not None
                and event.session_id not in {None, self.session_id}
            ):
                self.child_sessions.add(event.session_id)
            if isinstance(event, AssistantMessage) and event.parent_tool_use_id is None:
                text = "\n".join(
                    block.text
                    for block in event.content
                    if type(block).__name__ == "TextBlock"
                )
                identity = event_uuid or hashlib.sha256(text.encode()).hexdigest()
                record_visible_assistant_message(self.agent, identity, text)
            if isinstance(event, UserMessage):
                if event.uuid in self.pending_inputs:
                    expected = self.pending_inputs.pop(event.uuid)
                    if event.content != expected:
                        raise NativeProtocolError(
                            "native Claude changed the submitted input"
                        )
                    self.host_echoes.append(event.uuid)
                    await self.agent._native_transport.finish_message(
                        self.agent._native_transport.take_user_echo(event.uuid)
                    )
                elif self.inbox is not None and event.uuid in self.inbox.pending:
                    self.host_echoes.append(event.uuid)
                    handle = self.agent._native_transport.take_user_echo(event.uuid)

                    async def handoff(handle=handle):
                        await self.agent._native_transport.finish_message(handle)

                    self.inbox.observe_echo(event.uuid, event.content, handoff=handoff)
            if not isinstance(event, ResultMessage):
                continue
            if event.session_id in self.child_sessions:
                await self.agent._native_transport.release_result(event.uuid)
                continue
            if event.session_id != self.session_id or not event.uuid:
                raise NativeProtocolError(
                    "native result has invalid main-session identity"
                )
            await self.agent._confirm_native_identity(
                self.environment, event.session_id
            )
            if event.uuid in self.results:
                raise NativeProtocolError("native result was delivered twice")
            self.results.add(event.uuid)
            raw = {"type": "result", **dataclasses.asdict(event)}
            self.agent._native_results.append(raw)
            self.agent._native_result = raw
            self.agent._native_result_world_time_ns = (
                self.agent._native_transport.result_world_time_ns(event.uuid)
            )
            self.result_identity = event.uuid
            self.agent.logs_dir.mkdir(parents=True, exist_ok=True)
            with (self.agent.logs_dir / "native-turn-origins.jsonl").open(
                "a"
            ) as stream:
                stream.write(
                    json.dumps(
                        {
                            "session_id": self.session_id,
                            "result_id": event.uuid,
                            "origin": event.origin,
                            "accepted_host_inputs": self.host_echoes,
                            "queued_host_inputs": list(self.pending_inputs),
                            "source": (
                                "host_input"
                                if self.host_echoes
                                else "native_scheduled_trigger"
                                if isinstance(event.origin, dict)
                                and event.origin.get("kind") == "task-notification"
                                and event.origin.get("subkind") == "scheduled-trigger"
                                else "native_session"
                            ),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            self.host_echoes = []
            self._turn_init_world_time_ns = None
            self._turn_scheduled_trigger_observed = False
            self._turn_non_schedule_notification = False
            if event.subtype in {"error_max_turns", "max_turns"}:
                raise AgentMaxTurnsError("Native Claude reached its turn limit")
            if event.is_error:
                raise AgentAPIError(
                    "Native Claude failed: " + str(event.result or event.subtype)
                )
            # Seal an explicit marker (or a final-text protocol result) before
            # admitting queued user input.  The old order called
            # ``finish_turn`` first; a pending echo could therefore discard a
            # valid main-session completion and let a later ordinary reply
            # replace it.
            action = None
            protocol = getattr(self, "turn_protocol", None)
            terminal_action = getattr(protocol, "terminal_action", None)
            if callable(terminal_action) and isinstance(event.result, str):
                action = terminal_action(event.result)
            elif (
                getattr(self, "final_result_ends_episode", False)
                and isinstance(event.result, str)
                and event.result.strip()
            ):
                action = "DONE"
            if action is not None:
                result = NativeTurnResult(self.session_id, event.uuid, event.result)
                await _record_terminal_result(
                    self.environment, action, result, session=self
                )
                return result
            if self.pending_inputs:
                raise NativeProtocolError(
                    "native Claude completed before accepting input"
                )
            if self.inbox is not None and not await self.inbox.finish_turn(
                has_final_text=isinstance(event.result, str)
                and bool(event.result.strip())
            ):
                await self.release_turn()
                continue
            # Child AssistantMessage text and tool-prefacing prose never reach
            # this boundary. Only a nonempty native root-session delivery ends
            # the Life task; an empty result keeps the same session waiting.
            return NativeTurnResult(
                self.session_id,
                event.uuid,
                event.result or "",
            )
        raise NativeProtocolError("native Claude session ended without a final result")
