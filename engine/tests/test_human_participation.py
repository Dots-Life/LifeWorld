import asyncio
import json
from uuid import uuid4

import pytest
from fastapi import HTTPException

from lifeworld.model_service.human_participant import (
    HumanParticipant,
    configuration_path,
)
from lifeworld.model_service.participants import ParticipantSessions


def request(event="UserMessageDelivered"):
    return {
        "actor_id": "principal.llm:user",
        "turn_id": str(uuid4()),
        "system": "role",
        "input": json.dumps(
            {
                "context": {
                    "current_trigger": {"type": event, "payload": {"message": "请确认"}}
                }
            }
        ),
        "tools": [
            {
                "name": "confirm",
                "description": "本人确认",
                "input_schema": {"type": "object"},
            }
        ],
        "timeout_sec": 30,
    }


@pytest.mark.asyncio
async def test_human_uses_same_world_calls_and_does_not_act_without_input(tmp_path):
    owner = {"trial": "human-test", "principal": "actor:default", "model": "fixture"}
    path = configuration_path(tmp_path, owner["trial"])
    path.parent.mkdir()
    path.write_text('{"user_mode":"human"}')
    service = ParticipantSessions(tmp_path / "participants")
    first = request()
    await service.begin(owner, "token", first)
    try:
        for _ in range(100):
            session = next(iter(service.sessions.values()))
            if session.get("human") and session["human"].current:
                break
            await asyncio.sleep(0.001)
        human = session["human"]
        assert human.current["direct_question"]
        assert not service.public(service.owned_turn(owner, first["turn_id"]))["calls"]
        body = {
            "kind": "tool",
            "turn_id": first["turn_id"],
            "request_id": "one",
            "name": "confirm",
            "arguments": {},
        }
        result = human.submit(body)
        assert human.submit(body) is result
        with pytest.raises(HTTPException):
            human.submit({**body, "arguments": {"tamper": True}})
        state = await service.poll(owner, first["turn_id"])
        assert len(state["calls"]) == 1
        call = state["calls"][0]
        assert not result.done()  # UI cannot claim success before Engine receipt.
        service.result(
            owner,
            first["turn_id"],
            call["call_id"],
            {"ok": True, "result": {"confirmed": True}},
        )
        assert (await result)["ok"]
        reply = human.submit(
            {
                "kind": "reply",
                "turn_id": first["turn_id"],
                "request_id": "reply",
                "text": "已确认",
            }
        )
        # The single outlet (I-18): the reply is a notify_assistant call
        # committed by the Engine, and the native final text stays empty.
        for _ in range(100):
            state = await service.poll(owner, first["turn_id"])
            if state["calls"]:
                break
            await asyncio.sleep(0.001)
        [sent] = state["calls"]
        assert sent["name"] == "notify_assistant"
        assert sent["arguments"] == {"text": "已确认"}
        service.result(owner, first["turn_id"], sent["call_id"], {"ok": True})
        await reply
        state = await service.poll(owner, first["turn_id"])
        assert state["status"] == "completed"
        assert state["result"]["text"] == ""
        # A second human turn may have a different briefing, without creating an LLM session.
        second = {**request("HumanOperatorTurn"), "system": "different event briefing"}
        await service.begin(owner, "token", second)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_human_turn_uses_the_workspace_wait_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_HUMAN_WAIT_TIMEOUT_SEC", "7200")
    owner = {"trial": "human-timeout", "principal": "actor:default", "model": "fixture"}
    path = configuration_path(tmp_path, owner["trial"])
    path.parent.mkdir()
    path.write_text('{"user_mode":"human"}')
    service = ParticipantSessions(tmp_path / "participants")
    body = {**request(), "timeout_sec": 30}
    try:
        await service.begin(owner, "token", body)
        assert service.owned_turn(owner, body["turn_id"])["timeout_sec"] == 7200
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_human_turn_can_wait_without_a_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_HUMAN_WAIT_TIMEOUT_SEC", "0")
    owner = {
        "trial": "human-unlimited",
        "principal": "actor:default",
        "model": "fixture",
    }
    path = configuration_path(tmp_path, owner["trial"])
    path.parent.mkdir()
    path.write_text('{"user_mode":"human"}')
    service = ParticipantSessions(tmp_path / "participants")
    body = {**request(), "timeout_sec": 30}
    try:
        await service.begin(owner, "token", body)
        assert service.owned_turn(owner, body["turn_id"])["timeout_sec"] is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_notifications_do_not_wait_for_human_or_call_tools(tmp_path):
    calls = []

    async def execute(*args):
        calls.append(args)

    async def record(*args):
        pass

    async with HumanParticipant(
        session_id="s", root=tmp_path, definitions=[], execute=execute
    ) as human:
        result = await human.turn(
            "t", request("CommunicationMessageDelivered")["input"], record=record
        )
        assert result["text"] == "" and not calls and not human.current["waiting"]


def test_human_event_keeps_authority_and_commits_message(monkeypatch):
    from tests.participant_fixture import finished
    from tests.test_principal_package_actions import build

    monkeypatch.setenv("LIFEWORLD_USER_MODE", "human")
    _, _, runtime = build(action=False)
    registration = runtime.registry.registrations()[0]
    assert registration.policy.manifest.subscribes_to("HumanOperatorTurn")
    calls = []

    class Human:
        def run_turn(self, request, execute):
            context = json.loads(request["input"])
            assert context["context"]["current_trigger"]["type"] == "HumanOperatorTurn"
            calls.append(
                execute(
                    {
                        "call_id": "input-1",
                        "native_id": "input-1",
                        "name": "notify_assistant",
                        "arguments": {"text": "请优先处理预约"},
                    }
                )
            )
            return finished(request)

    registration.policy.model = Human()
    response = runtime.ask(
        registration.actor.actor_id,
        "human-intervention",
        request_id="human-1",
        _event_type="HumanOperatorTurn",
    )
    assert response["asked_count"] == 0
    assert runtime.message_outbox[-1]["text"] == "请优先处理预约"
    runtime.ask(
        registration.actor.actor_id,
        "human-intervention",
        request_id="human-1",
        _event_type="HumanOperatorTurn",
    )
    assert len(calls) == 1
