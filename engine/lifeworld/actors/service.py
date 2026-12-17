"""Reusable deterministic policies for service-provider actors."""

from __future__ import annotations

from copy import deepcopy

from ..apps.kernel_protocol import KernelIntent
from .protocol import (
    ActorDecision,
    ActorHumanMessage,
    ActorObservation,
    ActorPolicyManifest,
)


class RuleBasedServicePolicy:
    """Reply to projected messages using declarative, replayable rules."""

    manifest = ActorPolicyManifest(
        policy_id="actor.rule-based-service",
        owner_app_id="actor-runtime",
        actor_kinds=(
            "service_worker",
            "dispatcher",
            "clerk",
            "case_worker",
            "support_agent",
            "provider",
            "merchant",
            "caseworker",
            "resident",
        ),
        subscriptions=("CommunicationMessageDelivered",),
    )

    def decide(self, observation: ActorObservation) -> ActorDecision:
        state = deepcopy(observation.state)
        if not isinstance(state["responded_message_ids"], list):
            raise ValueError(
                "service Actor state.responded_message_ids must be a list"
            )
        if not isinstance(state["rules"], list):
            raise ValueError("service Actor state.rules must be a list")
        payload = observation.trigger.payload
        required_payload_fields = {
            "message_id",
            "recipient_ref",
            "sender_ref",
            "thread_id",
            "body",
            "channel",
        }
        missing = sorted(required_payload_fields - set(payload))
        if missing:
            raise ValueError(
                f"CommunicationMessageDelivered payload missing fields: {missing}"
            )
        text_fields = {
            field_name: payload[field_name]
            for field_name in required_payload_fields
        }
        if not all(isinstance(value, str) for value in text_fields.values()):
            raise ValueError(
                "CommunicationMessageDelivered Actor fields must be strings"
            )
        if any(value != value.strip() for value in text_fields.values()):
            raise ValueError(
                "CommunicationMessageDelivered Actor fields cannot have "
                "surrounding whitespace"
            )
        message_id = text_fields["message_id"]
        if not message_id:
            raise ValueError(
                "CommunicationMessageDelivered message_id cannot be empty"
            )
        if (
            message_id in state["responded_message_ids"]
            or text_fields["recipient_ref"] != observation.actor.actor_id
        ):
            return self._decision(observation, state, "no_message")

        selected = None
        for index, rule in enumerate(state["rules"]):
            if not isinstance(rule, dict) or set(rule) != {
                "keywords",
                "body",
                "subject",
                "delivery_delay_sec",
            }:
                raise ValueError(
                    f"service Actor rule {index} has invalid fields"
                )
            keywords = rule["keywords"]
            if (
                not isinstance(keywords, list)
                or not all(
                    isinstance(item, str)
                    and item
                    and item == item.strip()
                    for item in keywords
                )
            ):
                raise ValueError(
                    f"service Actor rule {index} keywords are invalid"
                )
            if not keywords or any(
                keyword in text_fields["body"] for keyword in keywords
            ):
                selected = rule
                break
        state["responded_message_ids"].append(message_id)
        if selected is None:
            return self._decision(observation, state, "no_message")
        reply = selected["body"]
        subject = selected["subject"]
        if (
            not isinstance(reply, str)
            or not reply
            or reply != reply.strip()
            or not isinstance(subject, str)
            or subject != subject.strip()
        ):
            raise ValueError("service Actor rule message text is invalid")
        delay = selected["delivery_delay_sec"]
        if (
            isinstance(delay, bool)
            or not isinstance(delay, int)
            or not 0 <= delay <= 86400
        ):
            raise ValueError("service Actor rule delivery delay is invalid")

        intent = KernelIntent(
            "communication.message.send",
            {
                "recipient_ref": text_fields["sender_ref"],
                "thread_id": text_fields["thread_id"],
                "subject": subject,
                "body": reply,
                "channel": text_fields["channel"],
                "delivery_delay_sec": delay,
            },
            resource_ref=f"thread:{text_fields['thread_id']}",
        )
        return self._decision(
            observation,
            state,
            "send_message",
            intents=(intent,),
            body=reply,
            subject=subject,
        )

    @staticmethod
    def _decision(
        observation: ActorObservation,
        state: dict,
        outcome_id: str,
        *,
        intents: tuple[KernelIntent, ...] = (),
        body: str = "",
        subject: str = "",
    ) -> ActorDecision:
        outcome = observation.actor.authority.fulfillment_policy.get(outcome_id)
        return ActorDecision(
            next_state=state,
            selected_outcome=outcome.outcome_id,
            claimed_effect=observation.actor.authority.claimed_effect_for(
                outcome.outcome_id, intents
            ),
            domain_intents=intents,
            human_message=ActorHumanMessage(body=body, subject=subject),
        )
