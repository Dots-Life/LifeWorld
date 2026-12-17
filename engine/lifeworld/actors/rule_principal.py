"""Explicit deterministic short-dialogue adapter for a Persona in the user role."""

from copy import deepcopy
from dataclasses import replace

from .protocol import (
    ActorPolicyManifest,
    ActorDecision,
    ActorHumanMessage,
    ACTOR_TIMER_EVENT,
)
from .scenario import scenario_event_trigger, scenario_trigger_event_types


class RulePrincipalPolicy:
    external_inference = False
    manifest = ActorPolicyManifest(
        policy_id="principal.rules",
        owner_app_id="principal",
        actor_kinds=("principal",),
        subscriptions=(),
        observation_topics=("UserMessageDelivered",),
    )

    def __init__(self, scenario):
        self.manifest = replace(
            type(self).manifest,
            subscriptions=scenario_trigger_event_types(
                scenario, trigger_types={"world_event"}
            ),
        )

    def decide(self, observation):
        state = deepcopy(observation.state)
        now = observation.trigger.at_sec
        pending = state.setdefault("rule_pending_replies", [])
        fired = set(state["fired_scenario_trigger_ids"])
        sent = set(state["sent_proactive_ids"])
        triggers = []
        incoming = observation.trigger.type == "UserMessageDelivered"
        if incoming:
            triggers.append(("ask", observation.trigger.payload["message"], 0))
        elif observation.trigger.type != ACTOR_TIMER_EVENT:
            row = scenario_event_trigger(
                state, trigger_type="world_event", event_type=observation.trigger.type
            )
            if row is not None and (not row["once"] or row["id"] not in fired):
                if row["decision"]["mode"] != "always":
                    raise ValueError(
                        "Rules Persona requires explicit always event decisions; LLM guards need an LLM strategy"
                    )
                triggers.append((row["id"], row["purpose"], row["delivery_delay_sec"]))
                fired.add(row["id"])
        for row in state["proactive_messages"]:
            if row["id"] not in sent and row["at_sec"] <= now:
                if row["decision"]["mode"] != "always":
                    raise ValueError(
                        "Rules Persona requires explicit always timer decisions"
                    )
                triggers.append((row["id"], row["purpose"], row["delivery_delay_sec"]))
                sent.add(row["id"])
        replies = []
        for _, text, scene_delay in triggers:
            selected = next(
                (
                    r
                    for r in state["rules"]
                    if not r["keywords"] or any(k in text for k in r["keywords"])
                ),
                None,
            )
            body = selected["body"] if selected else ""
            delay = (selected["delivery_delay_sec"] if selected else 0) + scene_delay
            if body:
                pending.append({"body": body, "at_sec": now + delay})
            if incoming:
                exchange = {
                    "kind": "agent_message",
                    "message": text,
                    "reply": body if not delay else "",
                    "constraint_revisions": [],
                    "at_sec": now,
                }
                state["asks"].append(exchange)
                state["dialogue_history"].append(exchange)
        for row in list(pending):
            if row["at_sec"] <= now:
                replies.append(row["body"])
                pending.remove(row)
        state["fired_scenario_trigger_ids"] = sorted(fired)
        state["sent_proactive_ids"] = sorted(sent)
        outcome = (
            "principal_answer"
            if incoming and replies
            else "send_user_message"
            if replies
            else "no_message"
        )
        observation.actor.authority.fulfillment_policy.get(outcome)
        wakes = [r["at_sec"] for r in pending] + [
            r["at_sec"]
            for r in state["proactive_messages"]
            if r["id"] not in sent and r["at_sec"] > now
        ]
        return ActorDecision(
            next_state=state,
            selected_outcome=outcome,
            claimed_effect=observation.actor.authority.claimed_effect_for(outcome, ()),
            domain_intents=(),
            human_message=ActorHumanMessage(body="\n".join(replies), subject=""),
            audit={"strategy_mode": "rules"},
            wake_at_sec=min(wakes) if wakes else None,
        )
