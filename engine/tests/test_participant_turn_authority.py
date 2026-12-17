"""Only an active, due participant turn can consume its own offered tools."""

from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest

from lifeworld.actors.model import ActorModelError
from lifeworld.actors.protocol import ActorDecisionRejected
from lifeworld.actors.participant_runtime import ParticipantCompletion
from tests.participant_fixture import finished
from tests.test_actor_trigger_timing import delayed_world


def prepared():
    world, runtime, registration, model, event = delayed_world(0)
    invocation = runtime.host.prepare(registration, event)
    request = runtime.participants.prepare(invocation)
    tool = next(t for t in request["tools"] if "capacity_reserve" in t["name"])
    call = {
        "call_id": str(uuid4()),
        "native_id": "native",
        "name": tool["name"],
        "arguments": {"ref": "booking:one", "quantity": 1},
    }
    return world, runtime, registration, invocation, request, call


def test_early_participant_start_has_no_business_or_state_effect():
    world, runtime, registration, model, event = delayed_world(86400)
    invocation = runtime.host.prepare(registration, event)
    before = runtime.snapshot()
    with pytest.raises(ActorDecisionRejected, match="not due"):
        runtime.participants.prepare(invocation)
    assert runtime.snapshot() == before
    assert not model.calls
    assert world.get_system("capacity").available("capacity:desk") == 1


@pytest.mark.parametrize("tamper", ["turn", "event", "retired"])
def test_wrong_or_retired_turn_cannot_use_actor_business_authority(tamper):
    world, runtime, registration, invocation, request, call = prepared()
    turn_id = request["turn_id"]
    if tamper == "turn":
        turn_id = str(uuid4())
    elif tamper == "event":
        invocation = replace(
            invocation, trigger=replace(invocation.trigger, event_id="other-event")
        )
    else:
        runtime.participants.retire(
            registration, {"message": "cancelled", "error_code": "fixture"}
        )
    before = runtime.snapshot()
    with pytest.raises(ActorModelError, match="active owning turn"):
        runtime.participants.execute(invocation, turn_id, call)
    assert runtime.snapshot() == before
    assert world.get_system("capacity").available("capacity:desk") == 1


def test_committed_call_replay_survives_completion_but_new_call_is_rejected():
    world, runtime, registration, invocation, request, call = prepared()
    result = runtime.participants.execute(invocation, request["turn_id"], call)
    assert result["ok"] and world.get_system("capacity").available("capacity:desk") == 0
    runtime._apply(
        runtime.participants.finish(
            ParticipantCompletion(invocation, finished(request))
        )
    )
    before = runtime.snapshot()
    assert runtime.participants.execute(invocation, request["turn_id"], call) == result
    with pytest.raises(ActorModelError, match="active owning turn"):
        runtime.participants.execute(
            invocation, request["turn_id"], {**call, "call_id": str(uuid4())}
        )
    assert runtime.snapshot() == before


def test_tool_not_offered_to_the_turn_is_rejected_before_business_write():
    world, runtime, registration, invocation, request, call = prepared()
    pending = registration.state["participant_turn"]
    pending["request"] = {**deepcopy(pending["request"]), "tools": []}
    result = runtime.participants.execute(invocation, request["turn_id"], call)
    assert not result["ok"]
    assert world.get_system("capacity").available("capacity:desk") == 1


@pytest.mark.parametrize("tamper", ["turn", "retired"])
def test_late_completion_cannot_retire_another_turn_or_resurrect_failed_work(tamper):
    world, runtime, registration, invocation, request, call = prepared()
    result = finished(request)
    if tamper == "turn":
        result["turn_id"] = str(uuid4())
    else:
        runtime.participants.retire(
            registration, {"message": "cancelled", "error_code": "fixture"}
        )
    before = runtime.snapshot()
    with pytest.raises(ActorModelError, match="active owning turn"):
        runtime.participants.finish(ParticipantCompletion(invocation, result))
    assert runtime.snapshot() == before
