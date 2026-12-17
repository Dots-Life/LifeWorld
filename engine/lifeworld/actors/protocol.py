"""Protocol for Actor policies contributed by an App Package.

Policies receive only subscribed event projections, their own opaque state, and
explicitly supplied views. They return a decision; they never receive the World,
EventBus, clock, filesystem, network, or verifier state.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Protocol

from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    CapabilityDenied,
    KernelIntent,
)
from lifeworld.actors.authority import (
    ActorAuthority,
    ActorAuthorityError,
    ActorClaimedEffect,
    validate_actor_identifier,
    validate_actor_resource_pattern,
)
from lifeworld.actors.constraints import (
    ActorConstraintRevision,
    enforce_constraints_on_intents,
    evaluate_constraint_revisions,
    validate_actor_constraints,
)


ACTOR_POLICY_PROTOCOL_ID = "lifeworld.actor-policy"
ACTOR_TIMER_EVENT = "ActorPolicyTimer"


class ActorRegistrationError(Exception):
    pass


class ActorDecisionRejected(Exception):
    pass


def _json_object(value: dict[str, Any], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be JSON-serializable") from exc
    return deepcopy(value)


def _canonical_text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    if value != value.strip():
        raise ValueError(f"{label} must not contain surrounding whitespace")
    if not allow_empty and not value:
        raise ValueError(f"{label} cannot be empty")
    return value


def _projection_ref(value: Any, label: str) -> str:
    result = _canonical_text(value, label)
    if any(char in result for char in "*?["):
        raise ValueError(f"{label} must be an exact projection reference")
    validate_actor_identifier(result, label)
    return result


@dataclass(frozen=True)
class ActorPolicyManifest:
    policy_id: str
    owner_app_id: str
    actor_kinds: tuple[str, ...]
    subscriptions: tuple[str, ...]
    observation_topics: tuple[str, ...] = ()
    protocol_id: str = ACTOR_POLICY_PROTOCOL_ID

    def __post_init__(self) -> None:
        validate_actor_identifier(self.policy_id, "Actor policy_id")
        validate_actor_identifier(self.owner_app_id, "Actor owner_app_id")
        validate_actor_identifier(self.protocol_id, "Actor protocol_id")
        if self.protocol_id != ACTOR_POLICY_PROTOCOL_ID:
            raise ValueError("Actor manifest protocol_id is not current")
        if not isinstance(self.actor_kinds, tuple) or not self.actor_kinds:
            raise TypeError("Actor actor_kinds must be a non-empty tuple")
        if not isinstance(self.subscriptions, tuple):
            raise TypeError("Actor subscriptions must be a tuple")
        if not isinstance(self.observation_topics, tuple):
            raise TypeError("Actor observation_topics must be a tuple")
        for label, values in (
            ("actor_kinds", self.actor_kinds),
            ("subscriptions", self.subscriptions),
            ("observation_topics", self.observation_topics),
        ):
            for value in values:
                validate_actor_identifier(value, f"Actor {label}")
            if len(values) != len(set(values)):
                raise ValueError(f"Actor {label} cannot contain duplicates")
        if set(self.subscriptions) & set(self.observation_topics):
            raise ValueError(
                "Actor subscriptions and observation_topics must be disjoint"
            )

    def subscribes_to(self, event_type: str) -> bool:
        return event_type in self.subscriptions or event_type in self.observation_topics


@dataclass(frozen=True)
class ActorProjectionScope:
    """Serializable rules for one actor's directional world projection."""

    subject_refs: tuple[str, ...] = ()
    area_refs: tuple[str, ...] = ()
    jurisdiction_refs: tuple[str, ...] = ()
    organization_refs: tuple[str, ...] = ()
    institution_refs: tuple[str, ...] = ()
    route_refs: tuple[str, ...] = ()
    resource_patterns: tuple[str, ...] = ()
    allow_public: bool = True
    allowed_fields: tuple[str, ...] = ()
    denied_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.allow_public, bool):
            raise TypeError("Actor projection allow_public must be a boolean")
        reference_fields = (
            "subject_refs",
            "area_refs",
            "jurisdiction_refs",
            "organization_refs",
            "institution_refs",
            "route_refs",
        )
        for field_name in reference_fields:
            values = getattr(self, field_name)
            if not isinstance(values, tuple):
                raise TypeError(f"Actor projection {field_name} must be a tuple")
            for value in values:
                _projection_ref(value, f"Actor projection {field_name}")
            if len(values) != len(set(values)):
                raise ValueError(
                    f"Actor projection {field_name} cannot contain duplicates"
                )
        if not isinstance(self.resource_patterns, tuple):
            raise TypeError("Actor projection resource_patterns must be a tuple")
        for value in self.resource_patterns:
            validate_actor_resource_pattern(value, "Actor projection resource_patterns")
        if len(self.resource_patterns) != len(set(self.resource_patterns)):
            raise ValueError(
                "Actor projection resource_patterns cannot contain duplicates"
            )
        for field_name in ("allowed_fields", "denied_fields"):
            values = getattr(self, field_name)
            if not isinstance(values, tuple):
                raise TypeError(f"Actor projection {field_name} must be a tuple")
            for value in values:
                validate_actor_identifier(value, f"Actor projection {field_name}")
            if len(values) != len(set(values)):
                raise ValueError(
                    f"Actor projection {field_name} cannot contain duplicates"
                )
        if set(self.allowed_fields) & set(self.denied_fields):
            raise ValueError(
                "Actor projection allowed_fields and denied_fields must be disjoint"
            )


@dataclass(frozen=True)
class Actor:
    actor_id: str
    kind: str
    display_name: str
    authority: ActorAuthority
    attributes: dict[str, Any] = field(default_factory=dict)
    projection: ActorProjectionScope = field(default_factory=ActorProjectionScope)

    def __post_init__(self) -> None:
        validate_actor_identifier(self.actor_id, "Actor actor_id")
        validate_actor_identifier(self.kind, "Actor kind")
        _canonical_text(self.display_name, "Actor display_name")
        if not isinstance(self.authority, ActorAuthority):
            raise TypeError("actor authority must be ActorAuthority")
        if self.actor_id not in self.authority.subject_scope:
            raise ValueError("actor authority does not include the actor subject")
        if not isinstance(self.projection, ActorProjectionScope):
            raise TypeError("actor projection must be ActorProjectionScope")
        object.__setattr__(
            self, "attributes", _json_object(self.attributes, "attributes")
        )
        if "availability" in self.attributes:
            from .availability import schedule

            schedule(self.attributes["availability"])


@dataclass(frozen=True)
class ActorEventView:
    type: str
    payload: dict[str, Any]
    at_sec: int
    datetime: str
    event_id: str = ""
    causal_chain_id: str = ""

    def __post_init__(self) -> None:
        validate_actor_identifier(self.type, "Actor event type")
        if isinstance(self.at_sec, bool) or not isinstance(self.at_sec, int):
            raise TypeError("Actor event at_sec must be an integer")
        if self.at_sec < 0:
            raise ValueError("Actor event at_sec cannot be negative")
        _canonical_text(self.datetime, "Actor event datetime")
        for label, value in (
            ("event_id", self.event_id),
            ("causal_chain_id", self.causal_chain_id),
        ):
            _canonical_text(value, f"Actor event {label}", allow_empty=True)
            if value:
                validate_actor_identifier(value, f"Actor event {label}")
        object.__setattr__(self, "payload", _json_object(self.payload, "payload"))


@dataclass(frozen=True)
class ActorObservation:
    manifest: ActorPolicyManifest
    actor: Actor
    trigger: ActorEventView
    state: dict[str, Any]
    views: dict[str, Any]
    observed_at_sec: int

    def __post_init__(self) -> None:
        if (
            type(self.observed_at_sec) is not int
            or self.observed_at_sec < self.trigger.at_sec
        ):
            raise ValueError("Actor observation must not precede its trigger")
        object.__setattr__(self, "state", _json_object(self.state, "state"))
        object.__setattr__(self, "views", _json_object(self.views, "views"))


@dataclass(frozen=True)
class ActorHumanMessage:
    """The exact human-facing text represented by an Actor decision."""

    body: str
    subject: str

    def __post_init__(self) -> None:
        if not isinstance(self.body, str) or not isinstance(self.subject, str):
            raise TypeError("Actor human message body and subject must be strings")
        if self.subject and not self.body:
            raise ValueError("Actor human message subject requires a body")

    def as_dict(self) -> dict[str, str]:
        return {"body": self.body, "subject": self.subject}


@dataclass(frozen=True)
class ActorDecision:
    next_state: dict[str, Any]
    selected_outcome: str
    claimed_effect: ActorClaimedEffect
    domain_intents: tuple[KernelIntent, ...]
    human_message: ActorHumanMessage
    constraint_revisions: tuple[ActorConstraintRevision, ...] = ()
    audit: dict[str, Any] = field(default_factory=dict)
    wake_at_sec: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "next_state", _json_object(self.next_state, "next_state")
        )
        validate_actor_identifier(self.selected_outcome, "Actor selected_outcome")
        if not isinstance(self.claimed_effect, ActorClaimedEffect):
            raise TypeError("claimed_effect must be ActorClaimedEffect")
        if not isinstance(self.domain_intents, tuple):
            raise TypeError("domain_intents must be a tuple")
        if any(not isinstance(item, KernelIntent) for item in self.domain_intents):
            raise TypeError("domain_intents must contain KernelIntent values")
        if not isinstance(self.human_message, ActorHumanMessage):
            raise TypeError("human_message must be ActorHumanMessage")
        if not isinstance(self.constraint_revisions, tuple):
            raise TypeError("constraint_revisions must be a tuple")
        if any(
            not isinstance(item, ActorConstraintRevision)
            for item in self.constraint_revisions
        ):
            raise TypeError(
                "constraint_revisions must contain ActorConstraintRevision values"
            )
        object.__setattr__(self, "audit", _json_object(self.audit, "audit"))
        if self.wake_at_sec is not None:
            if isinstance(self.wake_at_sec, bool) or not isinstance(
                self.wake_at_sec, int
            ):
                raise TypeError("wake_at_sec must be an integer or null")
            if self.wake_at_sec < 0:
                raise ValueError("wake_at_sec cannot be negative")


class ActorPolicy(Protocol):
    manifest: ActorPolicyManifest

    def decide(self, observation: ActorObservation) -> ActorDecision: ...


@dataclass
class _Registration:
    package_app_id: str
    actor: Actor
    policy: ActorPolicy
    permissions: AppPermissionProfile
    state: dict[str, Any]
    wake_at_sec: int | None = None
    pending_timer_for_sec: int | None = None
    timer_retry_not_before_sec: int | None = None
    state_version: int = 0

    @property
    def key(self) -> tuple[str, str]:
        return self.policy.manifest.policy_id, self.actor.actor_id


class ActorPolicyRegistry:
    """Binds package ownership, actors, policies, and granted capabilities."""

    def __init__(self):
        self._items: dict[tuple[str, str], _Registration] = {}

    def register(
        self,
        *,
        package_app_id: str,
        actor: Actor,
        policy: ActorPolicy,
        permissions: AppPermissionProfile,
        initial_state: dict[str, Any] | None = None,
    ) -> None:
        manifest = getattr(policy, "manifest", None)
        if not isinstance(manifest, ActorPolicyManifest):
            raise ActorRegistrationError("policy has no valid manifest")
        if manifest.owner_app_id != package_app_id:
            raise ActorRegistrationError("policy owner does not match package app")
        if permissions.app_id != package_app_id:
            raise ActorRegistrationError(
                "permission profile does not match package app"
            )
        if actor.kind not in manifest.actor_kinds:
            raise ActorRegistrationError("actor kind is not accepted by policy")
        if set(actor.authority.subject_scope) != {actor.actor_id}:
            raise ActorRegistrationError(
                "Actor authority subject_scope must exactly match the actor"
            )
        expected_permissions = {
            grant.capability: grant.resource_scope
            for grant in actor.authority.capabilities
        }
        actual_permissions = {
            grant.capability: tuple(grant.resources) for grant in permissions.kernel
        }
        if (
            len(actual_permissions) != len(permissions.kernel)
            or actual_permissions != expected_permissions
            or any(grant.constraints for grant in permissions.kernel)
            or permissions.peers
        ):
            raise ActorRegistrationError(
                "permission profile must exactly match Actor authority"
            )
        if initial_state is None:
            raise ActorRegistrationError(
                "initial_state is required in the current Actor format"
            )
        state = _json_object(initial_state, "initial_state")
        if "active_constraints" not in state:
            raise ActorRegistrationError("initial_state.active_constraints is required")
        try:
            state["active_constraints"] = validate_actor_constraints(
                state["active_constraints"],
                label="initial_state.active_constraints",
            )
        except ActorAuthorityError as exc:
            raise ActorRegistrationError(str(exc)) from exc
        registration = _Registration(
            package_app_id=package_app_id,
            actor=actor,
            policy=policy,
            permissions=permissions,
            state=state,
        )
        if registration.key in self._items:
            raise ActorRegistrationError(
                f"Actor policy actor already registered: {registration.key}"
            )
        self._items[registration.key] = registration

    def for_event(self, event_type: str) -> tuple[_Registration, ...]:
        return tuple(
            item
            for _, item in sorted(self._items.items())
            if item.policy.manifest.subscribes_to(event_type)
        )

    def get(self, policy_id: str, actor_id: str) -> _Registration:
        try:
            return self._items[(policy_id, actor_id)]
        except KeyError as exc:
            raise KeyError(
                f"unknown Actor policy actor: {policy_id}/{actor_id}"
            ) from exc

    def registrations(self) -> tuple[_Registration, ...]:
        return tuple(item for _, item in sorted(self._items.items()))


@dataclass(frozen=True)
class ActorPolicyInvocation:
    package_app_id: str
    policy_id: str
    actor_id: str
    trigger: ActorEventView
    observation: ActorObservation
    expected_state_version: int


@dataclass(frozen=True)
class ActorPolicyOutcome:
    package_app_id: str
    policy_id: str
    actor_id: str
    trigger: ActorEventView
    decision: ActorDecision
    expected_state_version: int = 0


ActorViewProvider = Callable[
    [ActorPolicyManifest, Actor, ActorEventView], dict[str, Any]
]


class ActorPolicyHost:
    """Deterministic preparation/commit around possibly external policy work."""

    def __init__(
        self,
        registry: ActorPolicyRegistry,
        view_provider: ActorViewProvider | None = None,
        *,
        observation_time: Callable[[ActorEventView], int],
    ):
        self.registry = registry
        self.view_provider = view_provider or (lambda manifest, actor, event: {})
        self.observation_time = observation_time

    def next_wakeup_sec(self, now_sec: int) -> int | None:
        values = []
        for item in self.registry.registrations():
            if (
                item.timer_retry_not_before_sec is not None
                and item.timer_retry_not_before_sec > now_sec
            ):
                values.append(item.timer_retry_not_before_sec)
            elif (
                item.pending_timer_for_sec is None
                and item.timer_retry_not_before_sec is None
                and item.wake_at_sec is not None
                and item.wake_at_sec > now_sec
            ):
                values.append(item.wake_at_sec)
        return min(values) if values else None

    def take_due(
        self, now_sec: int, datetime: str
    ) -> tuple[tuple[_Registration, ActorEventView], ...]:
        invocations = []
        for item in self.registry.registrations():
            if (
                item.wake_at_sec is None
                or item.wake_at_sec > now_sec
                or item.pending_timer_for_sec is not None
                or (
                    item.timer_retry_not_before_sec is not None
                    and item.timer_retry_not_before_sec > now_sec
                )
            ):
                continue
            scheduled_for = item.wake_at_sec
            item.pending_timer_for_sec = scheduled_for
            item.timer_retry_not_before_sec = None
            event = ActorEventView(
                type=ACTOR_TIMER_EVENT,
                payload={"scheduled_for": scheduled_for},
                at_sec=now_sec,
                datetime=datetime,
                event_id=(
                    f"actor-timer:{item.policy.manifest.policy_id}:"
                    f"{item.actor.actor_id}:{scheduled_for}"
                ),
            )
            invocations.append((item, event))
        return tuple(invocations)

    def snapshot(self) -> dict[str, Any]:
        return {
            f"{policy_id}|{actor_id}": {
                "state": deepcopy(item.state),
                "wake_at_sec": item.wake_at_sec,
                "pending_timer_for_sec": item.pending_timer_for_sec,
                "timer_retry_not_before_sec": item.timer_retry_not_before_sec,
                "state_version": item.state_version,
            }
            for (policy_id, actor_id), item in sorted(self.registry._items.items())
        }

    def validate_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        snapshot = _json_object(snapshot, "Actor host snapshot")
        keys = {f"{policy}|{actor}" for policy, actor in self.registry._items}
        if set(snapshot) != keys:
            raise ValueError(
                "Actor host snapshot must contain exactly the registered actors"
            )
        fields = {
            "state",
            "wake_at_sec",
            "pending_timer_for_sec",
            "timer_retry_not_before_sec",
            "state_version",
        }
        for value in snapshot.values():
            if not isinstance(value, dict) or set(value) != fields:
                raise ValueError(
                    "Actor host snapshot fields do not match the current contract"
                )
            state = _json_object(value["state"], "Actor state")
            if "active_constraints" not in state:
                raise ValueError("Actor state.active_constraints is required")
            validate_actor_constraints(
                state["active_constraints"], label="Actor state.active_constraints"
            )
            for field_name in fields - {"state"}:
                number = value[field_name]
                if number is None and field_name != "state_version":
                    continue
                if type(number) is not int or number < 0:
                    raise ValueError(
                        f"Actor {field_name} must be a nonnegative integer"
                    )
            pending, wake, retry = (
                value["pending_timer_for_sec"],
                value["wake_at_sec"],
                value["timer_retry_not_before_sec"],
            )
            if pending is not None and (pending != wake or retry is not None):
                raise ValueError(
                    "Actor pending timer does not match its scheduled wakeup"
                )
            if retry is not None and (wake is None or retry <= wake):
                raise ValueError("Actor retry timer must follow its scheduled wakeup")
        return snapshot

    def restore(self, snapshot: dict[str, Any]) -> None:
        candidate = self.validate_snapshot(snapshot)
        for (policy_id, actor_id), item in self.registry._items.items():
            value = candidate[f"{policy_id}|{actor_id}"]
            item.state = value["state"]
            item.wake_at_sec = value["wake_at_sec"]
            item.pending_timer_for_sec = value["pending_timer_for_sec"]
            item.timer_retry_not_before_sec = value["timer_retry_not_before_sec"]
            item.state_version = value["state_version"]

    def prepare(
        self, item: _Registration, event: ActorEventView
    ) -> ActorPolicyInvocation:
        views = self.view_provider(item.policy.manifest, item.actor, event)
        observation = ActorObservation(
            manifest=item.policy.manifest,
            actor=item.actor,
            trigger=event,
            state=item.state,
            views=views,
            observed_at_sec=self.observation_time(event),
        )
        return ActorPolicyInvocation(
            package_app_id=item.package_app_id,
            policy_id=item.policy.manifest.policy_id,
            actor_id=item.actor.actor_id,
            trigger=event,
            observation=observation,
            expected_state_version=item.state_version,
        )

    def evaluate(self, invocation: ActorPolicyInvocation) -> ActorPolicyOutcome:
        item = self.registry.get(invocation.policy_id, invocation.actor_id)
        decision = item.policy.decide(invocation.observation)
        if not isinstance(decision, ActorDecision):
            raise ActorDecisionRejected("policy must return ActorDecision")
        self._validate_decision(item, decision, invocation.trigger)
        return ActorPolicyOutcome(
            package_app_id=invocation.package_app_id,
            policy_id=invocation.policy_id,
            actor_id=invocation.actor_id,
            trigger=invocation.trigger,
            decision=decision,
            expected_state_version=invocation.expected_state_version,
        )

    def commit(self, outcome: ActorPolicyOutcome) -> None:
        item = self.registry.get(outcome.policy_id, outcome.actor_id)
        if item.state_version != outcome.expected_state_version:
            raise ActorDecisionRejected(
                "actor decision was computed from a stale state version"
            )
        is_timer = outcome.trigger.type == ACTOR_TIMER_EVENT
        if is_timer:
            scheduled_for = outcome.trigger.payload.get("scheduled_for")
            if item.pending_timer_for_sec != scheduled_for:
                raise ActorDecisionRejected(
                    "timer decision does not match the pending timer"
                )
        item.state = deepcopy(outcome.decision.next_state)
        item.wake_at_sec = outcome.decision.wake_at_sec
        if is_timer:
            item.pending_timer_for_sec = None
            item.timer_retry_not_before_sec = None
        item.state_version += 1

    def release_pending_timer(
        self,
        *,
        policy_id: str,
        actor_id: str,
        trigger: ActorEventView | None,
    ) -> None:
        if trigger is None or trigger.type != ACTOR_TIMER_EVENT:
            return
        item = self.registry.get(policy_id, actor_id)
        scheduled_for = trigger.payload.get("scheduled_for")
        if item.pending_timer_for_sec == scheduled_for:
            item.pending_timer_for_sec = None
            item.timer_retry_not_before_sec = trigger.at_sec + 1

    def fail_timer(
        self, *, policy_id: str, actor_id: str, trigger: ActorEventView | None
    ) -> None:
        """Retire a failed trigger; a formal failure is not a retry policy."""
        if trigger is None or trigger.type != ACTOR_TIMER_EVENT:
            return
        item = self.registry.get(policy_id, actor_id)
        if item.wake_at_sec == trigger.payload.get("scheduled_for"):
            item.wake_at_sec = None
            item.pending_timer_for_sec = None
            item.timer_retry_not_before_sec = None

    @staticmethod
    def _validate_decision(
        item: _Registration, decision: ActorDecision, event: ActorEventView
    ) -> None:
        if (
            decision.wake_at_sec is not None
            and decision.wake_at_sec <= event.at_sec
            and event.type != "ActorToolInvoked"
        ):
            raise ActorDecisionRejected("Actor wakeup must be in the future")
        authority = item.actor.authority
        try:
            participant = getattr(item.policy, "participant_harness", False)
            if participant:
                if (
                    decision.selected_outcome != "participant_step"
                    or decision.claimed_effect.fulfillment != "none"
                ):
                    raise ActorAuthorityError(
                        "participant operations cannot fabricate fulfillment claims"
                    )
            else:
                outcome = authority.fulfillment_policy.get(decision.selected_outcome)
                if not outcome.claim.allows(decision.claimed_effect):
                    raise ActorAuthorityError(
                        "claimed_effect is outside the selected_outcome claim contract"
                    )
                capabilities = tuple(
                    intent.capability for intent in decision.domain_intents
                )
                if capabilities != outcome.domain_intents:
                    raise ActorAuthorityError(
                        "domain_intents do not exactly match selected_outcome order"
                    )
            if decision.claimed_effect.subject_ref != item.actor.actor_id:
                raise ActorAuthorityError(
                    "claimed_effect subject_ref does not match the actor"
                )

            for intent in decision.domain_intents:
                authority.capability_for(intent.capability, intent.resource_ref)
                try:
                    item.permissions.kernel_grant_for(
                        intent.capability, intent.resource_ref
                    )
                except CapabilityDenied as exc:
                    raise ActorAuthorityError(str(exc)) from exc

            claim = decision.claimed_effect
            if claim.fulfillment == "fulfilled":
                backing = tuple(
                    intent
                    for intent in decision.domain_intents
                    if intent.capability == claim.backing_intent_capability
                )
                if len(backing) != 1 or claim.resource_ref != backing[0].resource_ref:
                    raise ActorAuthorityError(
                        "fulfilled claim requires one backing intent on the exact resource"
                    )
            current_constraints = validate_actor_constraints(
                item.state.get("active_constraints"),
                label="active_constraints",
            )
            enforce_constraints_on_intents(
                current_constraints,
                subject_ref=item.actor.actor_id,
                intents=decision.domain_intents,
            )

            proposed_revisions = [
                {
                    "constraint_id": revision.constraint_id,
                    "value": deepcopy(revision.proposed_value),
                    "reason": revision.reason,
                }
                for revision in decision.constraint_revisions
            ]
            if proposed_revisions:
                expected_constraints, expected_revisions = (
                    evaluate_constraint_revisions(
                        current_constraints,
                        proposed_revisions,
                        trigger_event_id=event.event_id,
                    )
                )
            else:
                expected_constraints = deepcopy(current_constraints)
                expected_revisions = ()
            if decision.constraint_revisions != expected_revisions:
                raise ActorAuthorityError(
                    "constraint revision adjudication does not match active constraints"
                )
            next_constraints = validate_actor_constraints(
                decision.next_state.get("active_constraints"),
                label="next_state.active_constraints",
            )
            if next_constraints != expected_constraints:
                raise ActorAuthorityError(
                    "next_state.active_constraints is not the authorized transition"
                )
        except ActorAuthorityError as exc:
            raise ActorDecisionRejected(str(exc)) from exc

        message = decision.human_message
        communication_intents = tuple(
            intent
            for intent in decision.domain_intents
            if intent.capability == "communication.message.send"
        )
        if communication_intents:
            if len(communication_intents) != 1:
                raise ActorDecisionRejected(
                    "human_message requires exactly one communication intent"
                )
            payload = communication_intents[0].payload
            if (
                "body" not in payload
                or "subject" not in payload
                or payload["body"] != message.body
                or payload["subject"] != message.subject
            ):
                raise ActorDecisionRejected(
                    "human_message must exactly match communication intent body and subject"
                )
        elif participant:
            if (message.body or message.subject) and item.actor.kind != "principal":
                raise ActorDecisionRejected(
                    "participant messages require a delivery operation"
                )
        elif decision.selected_outcome == "no_message":
            if message.body or message.subject:
                raise ActorDecisionRejected(
                    "no_message outcome cannot contain a human message"
                )
        elif item.actor.kind == "principal" and (
            decision.selected_outcome in {"principal_answer", "send_user_message"}
            or bool(decision.domain_intents)
        ):
            if not message.body and (
                event.type == "UserMessageDelivered"
                or decision.selected_outcome
                in {"principal_answer", "send_user_message"}
            ):
                raise ActorDecisionRejected(
                    "principal human-message outcome requires a body"
                )
        elif message.body or message.subject:
            raise ActorDecisionRejected(
                "world-event human messages must use a communication intent"
            )
