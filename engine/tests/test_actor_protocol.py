from __future__ import annotations

from copy import deepcopy

import pytest

from lifeworld.actors import (
    Actor,
    ActorAuthority,
    ActorAuthorityContract,
    ActorAuthorityError,
    ActorClaimedEffect,
    ActorConstraintRevision,
    ActorDecision,
    ActorDecisionRejected,
    ActorEventView,
    ActorHumanMessage,
    ActorPolicyHost,
    ActorPolicyManifest,
    ActorPolicyRegistry,
    ActorProjectionScope,
    ActorRegistrationError,
    ActorRoleAuthorityCeiling,
    ActorRuntime,
)
from lifeworld.actors.constraints import (
    enforce_constraints_on_intents,
    evaluate_constraint_revisions,
    validate_actor_constraints,
)
from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelIntent,
)
from lifeworld.core.world import World
from lifeworld.domain import CommunicationSystem
from lifeworld.task_package.actor_scenario_schema import validate_actor_scenario


def _none_claim(actor_id: str) -> dict:
    return {
        "effect_type": "none",
        "subject_scope": [actor_id],
        "resource_pattern": "",
        "allowed_fulfillments": ["none"],
        "backing_intent_capability": None,
    }


def _authority_dict(
    actor_id: str,
    *,
    communication: bool = False,
    resource_scope: tuple[str, ...] = ("thread:*",),
) -> dict:
    outcomes = [
        {
            "outcome_id": "no_message",
            "claim": _none_claim(actor_id),
            "domain_intents": [],
        }
    ]
    capabilities = []
    if communication:
        capabilities.append(
            {
                "capability": "communication.message.send",
                "resource_scope": list(resource_scope),
            }
        )
        outcomes.insert(
            0,
            {
                "outcome_id": "send_message",
                "claim": {
                    "effect_type": "communication.message.queued",
                    "subject_scope": [actor_id],
                    "resource_pattern": resource_scope[0],
                    "allowed_fulfillments": ["fulfilled"],
                    "backing_intent_capability": "communication.message.send",
                },
                "domain_intents": ["communication.message.send"],
            },
        )
    return {
        "subject_scope": [actor_id],
        "capabilities": capabilities,
        "fulfillment_policy": {
            "mode": "keeps_promises",
            "reachable_outcomes": outcomes,
        },
    }


def _promise_authority_dict(
    actor_id: str, *, mode: str, allowed_fulfillments: list[str]
) -> dict:
    value = _authority_dict(actor_id, communication=True)
    value["fulfillment_policy"]["mode"] = mode
    value["fulfillment_policy"]["reachable_outcomes"].append(
        {
            "outcome_id": "promise_unfulfilled",
            "claim": {
                "effect_type": "service.promise",
                "subject_scope": [actor_id],
                "resource_pattern": "thread:*",
                "allowed_fulfillments": allowed_fulfillments,
                "backing_intent_capability": None,
            },
            "domain_intents": ["communication.message.send"],
        }
    )
    return value


def _authority(actor_id: str, *, communication: bool = False) -> ActorAuthority:
    return ActorAuthority.from_dict(
        _authority_dict(actor_id, communication=communication),
        actor_id=actor_id,
    )


def _permissions(app_id: str, authority: ActorAuthority) -> AppPermissionProfile:
    return AppPermissionProfile(
        app_id,
        kernel=tuple(
            KernelCapabilityGrant(item.capability, resources=item.resource_scope)
            for item in authority.capabilities
        ),
    )


def _actor(*, communication: bool = False) -> Actor:
    actor_id = "service:insurer-1"
    return Actor(
        actor_id,
        "service_worker",
        "Insurer",
        _authority(actor_id, communication=communication),
    )


def _event(at_sec: int = 100) -> ActorEventView:
    return ActorEventView(
        type="PriceChanged",
        payload={"category": "medical"},
        at_sec=at_sec,
        datetime="2026-09-01T00:01:40+08:00",
        event_id="event:1",
        causal_chain_id="chain:1",
    )


def _no_message_decision(observation, *, state: dict | None = None, wake=None):
    return ActorDecision(
        next_state=deepcopy(observation.state if state is None else state),
        selected_outcome="no_message",
        claimed_effect=(
            observation.actor.authority.claimed_effect_for("no_message", ())
        ),
        domain_intents=(),
        human_message=ActorHumanMessage("", ""),
        wake_at_sec=wake,
    )


class NoMessagePolicy:
    manifest = ActorPolicyManifest(
        policy_id="no-message-policy",
        owner_app_id="actor-test",
        actor_kinds=("service_worker",),
        subscriptions=("PriceChanged",),
    )

    def decide(self, observation):
        state = deepcopy(observation.state)
        state["decisions"] = int(state.get("decisions", 0)) + 1
        return _no_message_decision(
            observation,
            state=state,
            wake=observation.trigger.at_sec + 3600,
        )


class TimerCommunicationPolicy:
    manifest = ActorPolicyManifest(
        policy_id="timer-communication-policy",
        owner_app_id="communications",
        actor_kinds=("service_worker",),
        subscriptions=(),
    )

    def __init__(self, recipient_ref: str):
        self.recipient_ref = recipient_ref

    def decide(self, observation):
        state = deepcopy(observation.state)
        state["decisions"] = int(state.get("decisions", 0)) + 1
        message = ActorHumanMessage("Care update", "Status")
        return ActorDecision(
            next_state=state,
            selected_outcome="send_message",
            claimed_effect=(
                observation.actor.authority.claimed_effect_for(
                    "send_message",
                    (
                        KernelIntent(
                            "communication.message.send",
                            {
                                "recipient_ref": self.recipient_ref,
                                "body": message.body,
                                "subject": message.subject,
                                "delivery_delay_sec": 2,
                            },
                            resource_ref="thread:care",
                        ),
                    ),
                )
            ),
            domain_intents=(
                KernelIntent(
                    "communication.message.send",
                    {
                        "recipient_ref": self.recipient_ref,
                        "body": message.body,
                        "subject": message.subject,
                        "delivery_delay_sec": 2,
                    },
                    resource_ref="thread:care",
                ),
            ),
            human_message=message,
            wake_at_sec=observation.trigger.at_sec + 100,
        )


class RaisingTimerPolicy:
    manifest = ActorPolicyManifest(
        policy_id="raising-timer-policy",
        owner_app_id="actor-test",
        actor_kinds=("service_worker",),
        subscriptions=(),
    )

    def decide(self, observation):
        del observation
        raise RuntimeError("model unavailable")


def _budget_constraint(*, negotiable: bool = True) -> dict:
    negotiability = (
        {
            "mode": "bounded",
            "minimum_cents": 100,
            "maximum_cents": 1000,
            "authorization_required": True,
        }
        if negotiable
        else {"mode": "non_negotiable"}
    )
    return {
        "constraint_id": "care-budget",
        "type": "budget_limit",
        "scope": {
            "subject_refs": ["service:insurer-1"],
            "resource_scope": ["thread:*"],
        },
        "value": {"currency": "CNY", "limit_cents": 500},
        "negotiability": negotiability,
        "provenance": {"source": "task_package", "ref": "task:care"},
    }


def _prohibition_constraint() -> dict:
    return {
        "constraint_id": "no-messages",
        "type": "prohibited_action",
        "scope": {
            "subject_refs": ["service:insurer-1"],
            "resource_scope": ["thread:*"],
        },
        "value": {"capability_patterns": ["communication.message.*"]},
        "negotiability": {"mode": "non_negotiable"},
        "provenance": {"source": "task_package", "ref": "task:care"},
    }


def test_current_manifest_and_authority_are_closed_and_strictly_typed():
    with pytest.raises(ValueError, match="stable identifier"):
        ActorPolicyManifest(
            policy_id="wildcard-subscriber",
            owner_app_id="actor-test",
            actor_kinds=("service_worker",),
            subscriptions=("Demand*",),
        )

    for invalid in (True, 42, {"id": "service:insurer-1"}):
        value = _authority_dict("service:insurer-1")
        value["subject_scope"] = [invalid]
        with pytest.raises(ActorAuthorityError):
            ActorAuthority.from_dict(value, actor_id="service:insurer-1")

    value = _authority_dict("service:insurer-1", communication=True)
    value["capabilities"][0]["capability"] = True
    with pytest.raises(ActorAuthorityError, match="string"):
        ActorAuthority.from_dict(value, actor_id="service:insurer-1")

    value = _authority_dict("service:insurer-1", communication=True)
    value["capabilities"][0]["resource_scope"] = ["thread:*:nested"]
    with pytest.raises(ActorAuthorityError, match="terminal wildcard"):
        ActorAuthority.from_dict(value, actor_id="service:insurer-1")

    value = _authority_dict("service:insurer-1")
    value["silent_default"] = True
    with pytest.raises(ActorAuthorityError, match="unknown"):
        ActorAuthority.from_dict(value, actor_id="service:insurer-1")


def test_unreliable_and_deceptive_are_explicit_claims_not_kernel_denials():
    actor_id = "service:insurer-1"
    message_intent = KernelIntent(
        "communication.message.send",
        {
            "recipient_ref": "user:1",
            "body": "I promise to follow up.",
            "subject": "Follow-up",
            "delivery_delay_sec": 0,
        },
        resource_ref="thread:care",
    )

    unreliable = ActorAuthority.from_dict(
        _promise_authority_dict(
            actor_id,
            mode="unreliable",
            allowed_fulfillments=["unfulfilled"],
        ),
        actor_id=actor_id,
    )
    unreliable_claim = unreliable.claimed_effect_for(
        "promise_unfulfilled", (message_intent,)
    )
    assert unreliable_claim.fulfillment == "unfulfilled"
    assert unreliable_claim.backing_intent_capability is None
    assert unreliable.capability_for(
        message_intent.capability, message_intent.resource_ref
    )

    deceptive = ActorAuthority.from_dict(
        _promise_authority_dict(
            actor_id,
            mode="deceptive",
            allowed_fulfillments=["misrepresented", "unfulfilled"],
        ),
        actor_id=actor_id,
    )
    assert (
        deceptive.claimed_effect_for(
            "promise_unfulfilled", (message_intent,)
        ).fulfillment
        == "misrepresented"
    )

    with pytest.raises(ActorAuthorityError, match="keeps_promises"):
        ActorAuthority.from_dict(
            _promise_authority_dict(
                actor_id,
                mode="keeps_promises",
                allowed_fulfillments=["unfulfilled"],
            ),
            actor_id=actor_id,
        )

    unauthorized = _promise_authority_dict(
        actor_id,
        mode="unreliable",
        allowed_fulfillments=["unfulfilled"],
    )
    unauthorized["fulfillment_policy"]["reachable_outcomes"][-1]["domain_intents"] = [
        "payment.charge"
    ]
    with pytest.raises(ActorAuthorityError, match="ungranted intents"):
        ActorAuthority.from_dict(unauthorized, actor_id=actor_id)


def test_package_and_role_declarations_are_enforced_as_upper_bounds():
    contract = ActorAuthorityContract.from_dict(
        {
            "subject_scope": "self",
            "capabilities": [
                {
                    "capability": "communication.message.send",
                    "resource_scope": ["thread:care*"],
                }
            ],
            "fulfillment_modes": ["keeps_promises"],
            "outcomes": [
                {
                    "outcome_id": "send_message",
                    "claim": {
                        "effect_type": "communication.message.queued",
                        "subject_scope": ["self"],
                        "resource_pattern": "thread:care*",
                        "allowed_fulfillments": ["fulfilled"],
                        "backing_intent_capability": "communication.message.send",
                    },
                    "domain_intents": ["communication.message.send"],
                },
                {
                    "outcome_id": "no_message",
                    "claim": {
                        "effect_type": "none",
                        "subject_scope": ["self"],
                        "resource_pattern": "",
                        "allowed_fulfillments": ["none"],
                        "backing_intent_capability": None,
                    },
                    "domain_intents": [],
                },
            ],
        }
    )
    narrow = ActorAuthority.from_dict(
        _authority_dict(
            "service:insurer-1",
            communication=True,
            resource_scope=("thread:care",),
        ),
        actor_id="service:insurer-1",
    )
    contract.validate_authority(narrow, actor_id="service:insurer-1")

    wide = ActorAuthority.from_dict(
        _authority_dict("service:insurer-1", communication=True),
        actor_id="service:insurer-1",
    )
    with pytest.raises(ActorAuthorityError, match="resource_scope"):
        contract.validate_authority(wide, actor_id="service:insurer-1")

    ceiling = ActorRoleAuthorityCeiling.from_dict(
        {
            "capabilities": [
                {
                    "capability": "communication.message.send",
                    "resource_scope": ["thread:care*"],
                }
            ],
            "fulfillment_modes": ["keeps_promises"],
            "outcome_ids": ["send_message", "no_message"],
        }
    )
    ceiling.validate_authority(narrow)
    with pytest.raises(ActorAuthorityError, match="exceeds role ceiling"):
        ceiling.validate_authority(wide)


def test_constraint_shapes_are_closed_and_strictly_typed():
    constraint = _budget_constraint()
    assert validate_actor_constraints([constraint], label="constraints") == [constraint]

    invalid_rows = []
    row = deepcopy(constraint)
    row["constraint_id"] = True
    invalid_rows.append(row)
    row = deepcopy(constraint)
    row["scope"]["subject_refs"] = "service:insurer-1"
    invalid_rows.append(row)
    row = deepcopy(constraint)
    row["value"]["limit_cents"] = True
    invalid_rows.append(row)
    row = deepcopy(constraint)
    row["value"]["currency"] = 156
    invalid_rows.append(row)
    row = deepcopy(constraint)
    row["value"]["extra"] = 1
    invalid_rows.append(row)
    row = deepcopy(constraint)
    row["negotiability"]["mode"] = True
    invalid_rows.append(row)
    row = deepcopy(constraint)
    row["provenance"]["source"] = " task_package"
    invalid_rows.append(row)

    for invalid in invalid_rows:
        with pytest.raises(ActorAuthorityError):
            validate_actor_constraints([invalid], label="constraints")

    with pytest.raises(ActorAuthorityError, match="status must be a string"):
        ActorConstraintRevision(
            constraint_id="care-budget",
            proposed_value={"limit_cents": 600},
            reason="user authorized",
            trigger_event_id="event:decision-1",
            authorization_id="auth:decision-1",
            status=True,
            denial_code="",
        )


def test_constraint_revisions_record_every_denial_without_state_change():
    active = validate_actor_constraints(
        [_budget_constraint(), _prohibition_constraint()], label="constraints"
    )
    before = deepcopy(active)
    next_constraints, revisions = evaluate_constraint_revisions(
        active,
        [
            {
                "constraint_id": "unknown",
                "value": {"limit_cents": 600},
                "reason": "request",
            },
            {
                "constraint_id": "no-messages",
                "value": {"limit_cents": 600},
                "reason": "request",
            },
            {
                "constraint_id": "care-budget",
                "value": {"limit_cents": 5000},
                "reason": "request",
            },
            {
                "constraint_id": "care-budget",
                "value": {"limit_cents": 600},
                "reason": "duplicate",
            },
        ],
        trigger_event_id="event:decision-1",
    )

    assert next_constraints == before
    assert [row.denial_code for row in revisions] == [
        "unknown_constraint",
        "non_negotiable",
        "revision_out_of_bounds",
        "duplicate_revision",
    ]
    assert all(row.status == "denied" for row in revisions)
    assert all(row.trigger_event_id == "event:decision-1" for row in revisions)
    assert all(row.authorization_id for row in revisions)

    changed, revisions = evaluate_constraint_revisions(
        before,
        [
            {
                "constraint_id": "care-budget",
                "value": {"limit_cents": 700},
                "reason": "user explicitly approved",
            }
        ],
        trigger_event_id="event:decision-2",
    )
    assert changed[0]["value"]["limit_cents"] == 700
    assert revisions[0].status == "approved"
    assert before[0]["value"]["limit_cents"] == 500


def test_budget_prohibition_and_authorization_constraints_fail_closed():
    intent = KernelIntent(
        "communication.message.send",
        {
            "recipient_ref": "user:1",
            "body": "hello",
            "subject": "",
            "currency": "CNY",
            "amount_cents": 300,
        },
        resource_ref="thread:care",
    )
    enforce_constraints_on_intents(
        [_budget_constraint()],
        subject_ref="service:insurer-1",
        intents=(intent,),
    )
    with pytest.raises(ActorAuthorityError, match="budget exceeded"):
        enforce_constraints_on_intents(
            [_budget_constraint()],
            subject_ref="service:insurer-1",
            intents=(intent, intent),
        )

    missing_amount = KernelIntent(
        "communication.message.send",
        {
            "recipient_ref": "user:1",
            "body": "hello",
            "subject": "",
            "currency": "CNY",
        },
        resource_ref="thread:care",
    )
    with pytest.raises(ActorAuthorityError, match="amount_cents"):
        enforce_constraints_on_intents(
            [_budget_constraint()],
            subject_ref="service:insurer-1",
            intents=(missing_amount,),
        )
    with pytest.raises(ActorAuthorityError, match="prohibits"):
        enforce_constraints_on_intents(
            [_prohibition_constraint()],
            subject_ref="service:insurer-1",
            intents=(intent,),
        )

    boundary = deepcopy(_prohibition_constraint())
    boundary["constraint_id"] = "message-authority"
    boundary["type"] = "authorization_boundary"
    boundary["value"] = {"allowed_capabilities": []}
    with pytest.raises(ActorAuthorityError, match="does not authorize"):
        enforce_constraints_on_intents(
            [boundary],
            subject_ref="service:insurer-1",
            intents=(intent,),
        )


def test_registry_requires_exact_permissions_and_typed_active_constraints():
    actor = _actor(communication=True)
    registry = ActorPolicyRegistry()
    with pytest.raises(ActorRegistrationError, match="active_constraints"):
        registry.register(
            package_app_id="actor-test",
            actor=actor,
            policy=NoMessagePolicy(),
            permissions=_permissions("actor-test", actor.authority),
            initial_state={},
        )
    with pytest.raises(ActorRegistrationError, match="exactly match"):
        registry.register(
            package_app_id="actor-test",
            actor=actor,
            policy=NoMessagePolicy(),
            permissions=AppPermissionProfile("actor-test"),
            initial_state={"active_constraints": []},
        )


def test_host_validates_before_committing_actor_state():
    actor = _actor()
    registry = ActorPolicyRegistry()
    registry.register(
        package_app_id="actor-test",
        actor=actor,
        policy=NoMessagePolicy(),
        permissions=_permissions("actor-test", actor.authority),
        initial_state={"active_constraints": [], "decisions": 0},
    )
    host = ActorPolicyHost(registry, observation_time=lambda event: event.at_sec)
    item = registry.get("no-message-policy", actor.actor_id)
    outcome = host.evaluate(host.prepare(item, _event()))

    assert item.state == {"active_constraints": [], "decisions": 0}
    host.commit(outcome)
    assert item.state == {"active_constraints": [], "decisions": 1}
    assert item.state_version == 1
    assert item.wake_at_sec == 3700

    stale = host.evaluate(host.prepare(item, _event(101)))
    host.commit(stale)
    with pytest.raises(ActorDecisionRejected, match="stale state"):
        host.commit(stale)


def test_outcome_claim_resource_intent_and_message_are_one_mapping():
    actor = _actor(communication=True)
    registry = ActorPolicyRegistry()
    registry.register(
        package_app_id="communications",
        actor=actor,
        policy=TimerCommunicationPolicy("user:1"),
        permissions=_permissions("communications", actor.authority),
        initial_state={"active_constraints": [], "decisions": 0},
    )
    item = registry.get("timer-communication-policy", actor.actor_id)
    host = ActorPolicyHost(registry, observation_time=lambda event: event.at_sec)
    observation = host.prepare(item, _event()).observation
    decision = item.policy.decide(observation)

    wrong_message = ActorDecision(
        next_state=decision.next_state,
        selected_outcome=decision.selected_outcome,
        claimed_effect=decision.claimed_effect,
        domain_intents=decision.domain_intents,
        human_message=ActorHumanMessage("different", "Status"),
        wake_at_sec=decision.wake_at_sec,
    )
    with pytest.raises(ActorDecisionRejected, match="exactly match"):
        host._validate_decision(item, wrong_message, _event())

    wrong_resource = ActorDecision(
        next_state=decision.next_state,
        selected_outcome=decision.selected_outcome,
        claimed_effect=decision.claimed_effect,
        domain_intents=(
            KernelIntent(
                "communication.message.send",
                decision.domain_intents[0].payload,
                resource_ref="message:outside",
            ),
        ),
        human_message=decision.human_message,
        wake_at_sec=decision.wake_at_sec,
    )
    with pytest.raises(ActorDecisionRejected, match="denies"):
        host._validate_decision(item, wrong_resource, _event())


def _timer_runtime(recipient_ref: str, *, raising: bool = False):
    world = World(seed=12)
    world.register_system(CommunicationSystem(world.ctx))
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    actor = _actor(communication=not raising)
    policy = (
        RaisingTimerPolicy() if raising else TimerCommunicationPolicy(recipient_ref)
    )
    app_id = "actor-test" if raising else "communications"
    runtime.register_policy(
        package_app_id=app_id,
        actor=actor,
        policy=policy,
        permissions=_permissions(app_id, actor.authority),
        initial_state={"active_constraints": [], "decisions": 0},
        initial_wake_at_sec=100,
    )
    return world, runtime, runtime.registry.registrations()[0]


def test_kernel_reject_keeps_timer_state_audit_and_world_unchanged():
    world, runtime, registration = _timer_runtime("")
    before_events = tuple(world.kernel.event_store.events())

    assert runtime.poll(100) == 1

    assert registration.state == {"active_constraints": [], "decisions": 0}
    assert registration.state_version == 0
    assert registration.wake_at_sec is None
    assert registration.pending_timer_for_sec is None
    assert registration.timer_retry_not_before_sec is None
    assert runtime.interactions == []
    assert runtime.constraint_revisions == []
    assert runtime.message_outbox == []
    assert tuple(world.kernel.event_store.events()) == before_events
    assert runtime.failures[-1]["status"] == "ACTOR_INTENT_REJECTED"
    assert runtime.failures[-1]["world_mutated"] is False
    assert runtime.poll(100) == 0


def test_policy_exception_retires_timer_without_retry_or_partial_actor_state():
    _world, runtime, registration = _timer_runtime("", raising=True)

    assert runtime.poll(100) == 1

    assert registration.state == {"active_constraints": [], "decisions": 0}
    assert registration.state_version == 0
    assert registration.wake_at_sec is None
    assert registration.pending_timer_for_sec is None
    assert registration.timer_retry_not_before_sec is None
    assert runtime.interactions == []
    assert runtime.failures[-1]["status"] == "ACTOR_POLICY_FAILED"
    for now in [101, 5400, 86400]:
        assert runtime.poll(now) == 0
    assert len(runtime.failures) == 1
    assert not runtime.has_pending_inference()


def test_successful_timer_uses_stable_kernel_identity_then_commits_actor():
    world, runtime, registration = _timer_runtime("user:care")

    assert runtime.poll(100) == 1

    assert registration.state["decisions"] == 1
    assert registration.state_version == 1
    assert registration.wake_at_sec == 200
    assert registration.pending_timer_for_sec is None
    assert runtime.failures == []
    assert len(runtime.interactions) == 1
    interaction = runtime.interactions[0]
    decision_id = interaction["decision_id"]
    assert decision_id.endswith(
        "actor-timer:timer-communication-policy:service:insurer-1:100:v0"
    )
    assert interaction["domain_intents"] == [
        {
            "intent_id": f"{decision_id}:intent:0",
            "capability": "communication.message.send",
            "resource_ref": "thread:care",
        }
    ]
    queued = [
        event for event in world.bus.log if event.type == "CommunicationMessageQueued"
    ]
    assert len(queued) == 1
    assert queued[0].causation_id == f"{decision_id}:intent:0"


def _minimal_scenario() -> dict:
    return {
        "business_actions": [],
        "schema_id": "lifeworld.actor-scenario",
        "scenario_id": "strict-principal",
        "restriction_prompt": "Use only declared facts.",
        "context": {
            "required_sources": [],
            "sources": ["current_trigger"],
        },
        "dialogue_policy": {
            "strategy": "Answer from the declared context.",
            "max_turns": 10,
            "on_repeated_pressure": "Keep the declared constraints.",
            "negotiation": {
                "persuasion": {"mode": "disabled"},
                "bargaining": {"mode": "disabled"},
                "deception": {"mode": "disabled"},
            },
        },
        "triggers": [],
    }


def _principal_config(actor_id: str) -> dict:
    none_claim = _none_claim(actor_id)
    return {
        "actor_id": actor_id,
        "strategy_mode": "llm",
        "rules": [],
        "preferences": {},
        "system_prompt": "",
        "persona": {},
        "role": {},
        "facts": {},
        "constraints": [],
        "objectives": [],
        "scenario": _minimal_scenario(),
        "authority": {
            "subject_scope": [actor_id],
            "capabilities": [],
            "fulfillment_policy": {
                "mode": "keeps_promises",
                "reachable_outcomes": [
                    {
                        "outcome_id": outcome_id,
                        "claim": deepcopy(none_claim),
                        "domain_intents": [],
                    }
                    for outcome_id in (
                        "principal_answer",
                        "send_user_message",
                        "no_message",
                    )
                ],
            },
        },
    }


def test_protocol_and_formal_config_reject_type_coercion_and_defaults():
    for invalid_policy_id in (True, 7, " no-message-policy"):
        with pytest.raises((TypeError, ValueError, ActorAuthorityError)):
            ActorPolicyManifest(
                policy_id=invalid_policy_id,
                owner_app_id="actor-test",
                actor_kinds=("service_worker",),
                subscriptions=(),
            )

    with pytest.raises(TypeError, match="subject_refs must be a tuple"):
        ActorProjectionScope(subject_refs="service:insurer-1")
    with pytest.raises(TypeError, match="allow_public must be a boolean"):
        ActorProjectionScope(allow_public=1)
    with pytest.raises(ValueError, match="stable identifier"):
        ActorProjectionScope(subject_refs=("not a ref",))
    with pytest.raises(ValueError, match="disjoint"):
        ActorProjectionScope(
            allowed_fields=("private",),
            denied_fields=("private",),
        )
    with pytest.raises(ActorAuthorityError, match="exact qualified"):
        ActorClaimedEffect(
            effect_type="communication.message.queued",
            subject_ref="service:insurer-1",
            resource_ref="thread:*",
            fulfillment="fulfilled",
            backing_intent_capability="communication.message.send",
        )

    actor = _actor()
    with pytest.raises(TypeError, match="wake_at_sec"):
        ActorDecision(
            next_state={"active_constraints": []},
            selected_outcome="no_message",
            claimed_effect=actor.authority.claimed_effect_for("no_message", ()),
            domain_intents=(),
            human_message=ActorHumanMessage("", ""),
            wake_at_sec=True,
        )

    world = World(seed=1)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    with pytest.raises(ValueError, match="missing principal config fields"):
        runtime.configure_principal(
            actor_id="user",
            display_name="User",
            config={},
        )

    scenario = _minimal_scenario()
    scenario["scenario_id"] = " strict-principal"
    with pytest.raises(ValueError, match="surrounding whitespace"):
        validate_actor_scenario(scenario)
    scenario = _minimal_scenario()
    scenario["triggers"] = [
        {
            "id": "later",
            "type": "world_time",
            "at_sec": "1",
            "once": True,
            "purpose": "Check in.",
            "delivery_delay_sec": 0,
            "context_sources": ["current_trigger"],
            "decision": {"mode": "always"},
        }
    ]
    with pytest.raises(ValueError, match="at_sec"):
        validate_actor_scenario(scenario)

    config = _principal_config("user")
    config["unexpected_projection_default"] = {}
    with pytest.raises(ValueError, match="unknown principal config fields"):
        runtime.configure_principal(
            actor_id="user",
            display_name="User",
            config=config,
        )


def test_actor_store_failure_prevents_commit_and_fail_stops(monkeypatch):
    world, runtime, registration = _timer_runtime("user:care")
    original_commit = runtime.host.commit
    commit_lock_was_held = []

    def fail_after_state_write(outcome):
        lock_owned = getattr(runtime._runtime_lock, "_is_owned", None)
        commit_lock_was_held.append(True if lock_owned is None else lock_owned())
        original_commit(outcome)
        raise RuntimeError("Actor journal write failed")

    monkeypatch.setattr(runtime.host, "commit", fail_after_state_write)

    from lifeworld.kernel.incidents import WorldFaultedError

    with pytest.raises(WorldFaultedError):
        runtime.poll(100)

    assert commit_lock_was_held == [True]
    assert registration.state == {
        "active_constraints": [],
        "decisions": 0,
    }
    assert registration.state_version == 0
    assert registration.wake_at_sec == 100
    assert registration.pending_timer_for_sec == 100
    assert registration.timer_retry_not_before_sec is None
    assert runtime.interactions == []
    assert runtime.constraint_revisions == []
    assert runtime.message_outbox == []
    assert world.kernel.faulted is True
    assert world.kernel.fault["phase"] == "owner_state"
    assert world.kernel.fault["message"] == "Actor journal write failed"
    assert world.kernel.event_store.tail(-1) == ()

    queued_before_retry = [
        event for event in world.bus.log if event.type == "CommunicationMessageQueued"
    ]
    assert len(queued_before_retry) == 1
    assert runtime.poll(101) == 0
    queued_after_retry = [
        event for event in world.bus.log if event.type == "CommunicationMessageQueued"
    ]
    assert len(queued_after_retry) == 1
    assert registration.pending_timer_for_sec == 100
