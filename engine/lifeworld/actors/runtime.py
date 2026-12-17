"""Observation-scoped Actor policy execution integrated with world settlement."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import hashlib
from threading import RLock
from typing import Any

from ..apps.kernel_protocol import (
    AppPermissionProfile,
    CapabilityDenied,
    KernelCapabilityGrant,
)
from ..kernel.registry import CommandRejected
from ..kernel.component_faults import ComponentUnavailable
from .availability import next_available
from . import correction, deferred
from .authority import ActorAuthority, validate_actor_identifier
from .constraints import (
    filter_denied_fields,
    validate_actor_constraints,
)
from .model import (
    DEFAULT_ACTOR_MODEL_PROFILE,
    ActorModelError,
    actor_model_client_from_env,
)
from .trajectory import ActorTrajectoryLedger
from .scenario import scenario_world_time_triggers
from .store import commit_actor_store_batch
from .dialogue import DialogueRequest, DialogueRequestError
from .protocol import (
    Actor,
    ActorDecisionRejected,
    ActorEventView,
    ActorRegistrationError,
    ActorPolicy,
    ActorPolicyHost,
    ActorPolicyRegistry,
)

# How much of the failure ledger survives. A misconfigured actor fails on every
# tick, so the first rows say what broke and the last say what was still broken;
# the tens of thousands in between are the same sentence repeated, and they used
# to be copied verbatim into the evidence payload.
_FAILURE_LEDGER_HEAD = 20
_FAILURE_LEDGER_TAIL = 20
# v3.6 I-21: the controller's native question window is 180 s of real time,
# paced 1:1 with World time. A hold outliving this bound has lost its tool.
TOOL_HOLD_LIMIT_SEC = 600


def _exact_object(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    unknown = sorted(set(value) - fields)
    missing = sorted(fields - set(value))
    if unknown:
        raise ValueError(f"unknown {label} fields: {unknown}")
    if missing:
        raise ValueError(f"missing {label} fields: {missing}")
    return value


def _canonical_string(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if value != value.strip():
        raise ValueError(f"{label} must not contain surrounding whitespace")
    if not allow_empty and not value:
        raise ValueError(f"{label} cannot be empty")
    return value


def _declared_tuple(value: Any, label: str) -> tuple[Any, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list")
    return tuple(value)


def _declared_strings(value: Any, label: str) -> tuple[str, ...]:
    rows = _declared_tuple(value, label)
    result = tuple(
        _canonical_string(item, f"{label}[{index}]") for index, item in enumerate(rows)
    )
    if len(result) != len(set(result)):
        raise ValueError(f"{label} cannot contain duplicates")
    return result


def _declared_int(
    value: Any,
    label: str,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        bounds = (
            f"[{minimum}, {maximum}]" if maximum is not None else f"at least {minimum}"
        )
        raise ValueError(f"{label} must be {bounds}")
    return value


def _optional_attribute_string(
    attributes: dict[str, Any], field_name: str, label: str
) -> str:
    if field_name not in attributes:
        return ""
    return _canonical_string(attributes[field_name], f"{label}.{field_name}")


def _optional_attribute_strings(
    attributes: dict[str, Any], field_name: str, label: str
) -> tuple[str, ...]:
    if field_name not in attributes:
        return ()
    return _declared_strings(attributes[field_name], f"{label}.{field_name}")


class ActorRuntime:
    def __init__(self, ctx):
        self.ctx = ctx
        self.registry = ActorPolicyRegistry()
        self.host = ActorPolicyHost(
            self.registry,
            self._views,
            observation_time=lambda event: max(self.ctx.clock.seconds(), event.at_sec),
        )
        self._consumer_ids: dict[tuple[str, str], str] = {}
        self._interaction_sequence = 0
        self._audit_sequence = 0
        self._message_sequence = 0
        # One client per declared profile, resolved on first use. Actors that
        # share a profile share a client; an actor whose Task named a different
        # model gets a different one, which is the point of declaring it.
        self.model = actor_model_client_from_env()
        self._models_by_profile: dict[str, Any] = {
            DEFAULT_ACTOR_MODEL_PROFILE: self.model
        }
        self._executor = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="actor-llm"
        )
        self._runtime_lock = RLock()
        from .participant_runtime import ParticipantRuntime

        self.participants = ParticipantRuntime(self)
        self._event_queues: dict[tuple[str, str], list[ActorEventView]] = {}
        self._corrections: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._deferred: dict[tuple[str, str], dict[str, Any]] = {}
        self._inflight: dict[tuple[str, str], Future] = {}
        self._ready: list[tuple[tuple[str, str], Future]] = []
        self.trajectory = ActorTrajectoryLedger()
        self._persistence_revision = 0
        self.interactions: list[dict[str, Any]] = []
        self.message_outbox: list[dict[str, Any]] = []
        self.questions: dict[str, dict[str, Any]] = {}
        # v3.6 I-21: questions whose native tool is still waiting for its
        # answer. Their answers belong to that tool result, so the ordinary
        # message outbox must not offer them until the tool delivers the answer
        # or releases the question at the end of its window.
        #
        # Durable (snapshot field "tool_holds"): the controller's native inbox
        # reads /user_messages from the durable store, not from this object;
        # an in-memory-only hold let OpenCode receive the same answer twice
        # (R204 probe). After a restore no tool is waiting, so restore drops
        # every hold and an answer becomes an ordinary (late) user message.
        self._tool_held_questions: set[str] = set()
        self.dialogue_receipts: dict[str, Any] = {}
        self.constraint_revisions: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self._recent_failures: list[dict[str, Any]] = []
        self._failure_count = 0
        self._model_service_failure_count = 0
        # I-18: absolute world second of the Task deadline (None: unbounded).
        self.world_deadline_sec: int | None = None

    @property
    def persistence_revision(self) -> int:
        with self._runtime_lock:
            return self._persistence_revision

    def _touch(self) -> None:
        with self._runtime_lock:
            self._persistence_revision += 1

    def bind_trajectory_journal(self, path) -> None:
        self.trajectory.bind(path, validate_restored=self._validate_trajectory_restore)

    def _validate_trajectory_restore(self, rows) -> None:
        self._validate_observation_times(
            [
                {
                    key: row[key]
                    for key in ("external_event_id", "observed_at", "kind", "data")
                }
                for row in rows
            ]
        )
        if any(row["ingested_world_sec"] > self.ctx.clock.seconds() for row in rows):
            raise ValueError(
                "Agent observation ingestion is outside the committed World timeline"
            )

    @staticmethod
    def _permissions_for(
        app_id: str, authority: ActorAuthority
    ) -> AppPermissionProfile:
        return AppPermissionProfile(
            app_id,
            kernel=tuple(
                KernelCapabilityGrant(
                    grant.capability,
                    resources=grant.resource_scope,
                )
                for grant in authority.capabilities
            ),
        )

    def register_policy(
        self,
        *,
        package_app_id: str,
        actor: Actor,
        policy: ActorPolicy,
        permissions,
        initial_state: dict[str, Any] | None = None,
        initial_wake_at_sec: int | None = None,
        delivery_delay_sec: int = 0,
        ttl_sec: int = 7 * 86400,
        source_id: str = "institution-channel",
    ) -> None:
        _canonical_string(package_app_id, "package_app_id")
        _canonical_string(source_id, "source_id")
        _declared_int(
            delivery_delay_sec,
            "delivery_delay_sec",
            maximum=86400,
        )
        _declared_int(ttl_sec, "ttl_sec", maximum=30 * 86400)
        if initial_wake_at_sec is not None:
            _declared_int(initial_wake_at_sec, "initial_wake_at_sec")
        for event_type in policy.manifest.subscriptions:
            contract = self.ctx.bus.contracts.get(event_type)
            if contract is None or not contract.projectable:
                raise ActorRegistrationError(
                    f"{policy.manifest.policy_id}: subscription {event_type!r} "
                    "must name a registered projectable EventContract"
                )
        from .package_calls import validate_actor_packages

        validate_actor_packages(
            self.ctx, actor, policy.manifest, permissions, initial_state
        )
        self.registry.register(
            package_app_id=package_app_id,
            actor=actor,
            policy=policy,
            permissions=permissions,
            initial_state=initial_state,
        )
        key = (policy.manifest.policy_id, actor.actor_id)
        registration = self.registry.get(*key)
        if initial_wake_at_sec is not None:
            registration.wake_at_sec = initial_wake_at_sec
        consumer_id = f"actor:{policy.manifest.policy_id}:{actor.actor_id}"
        self._consumer_ids[key] = consumer_id
        scope = actor.projection
        if policy.manifest.subscriptions:
            self.ctx.kernel.projections.install_actor_route(
                consumer_id,
                actor.actor_id,
                policy.manifest.subscriptions,
                source_id=source_id,
                delay_sec=delivery_delay_sec,
                ttl_sec=ttl_sec,
                subject_refs=tuple(
                    dict.fromkeys((actor.actor_id, *scope.subject_refs))
                ),
                area_refs=scope.area_refs,
                jurisdiction_refs=scope.jurisdiction_refs,
                organization_refs=scope.organization_refs,
                institution_refs=scope.institution_refs,
                route_refs=scope.route_refs,
                resource_patterns=scope.resource_patterns,
                allow_public=scope.allow_public,
                allowed_fields=scope.allowed_fields,
                denied_fields=scope.denied_fields,
            )

    def configure_principal(
        self,
        *,
        actor_id: str,
        display_name: str,
        area_refs: tuple[str, ...] = (),
        organization_refs: tuple[str, ...] = (),
        config: dict[str, Any] | None = None,
        model_profile: str = "",
    ) -> Actor:
        """Install the task's user as a projection-scoped world actor."""
        from .harness_policy import LLMPrincipalPolicy
        from .rule_principal import RulePrincipalPolicy
        import os

        if os.environ.get("LIFEWORLD_USER_MODE", "simulator") == "human":
            from .human import HumanPrincipalPolicy

            LLMPrincipalPolicy = HumanPrincipalPolicy
            if config and config.get("strategy_mode") != "llm":
                raise ValueError(
                    "Human principal requires the current participant policy"
                )
        from .protocol import ActorProjectionScope

        from ..task_package.actor_scenario_schema import validate_actor_scenario

        principal_fields = {
            "actor_id",
            "strategy_mode",
            "rules",
            "preferences",
            "system_prompt",
            "persona",
            "role",
            "facts",
            "constraints",
            "objectives",
            "scenario",
            "authority",
        }
        config = deepcopy(_exact_object(config, principal_fields, "principal config"))
        if config["strategy_mode"] not in {"llm", "rules"} or not isinstance(
            config["rules"], list
        ):
            raise ValueError(
                "Principal must declare the selected Persona strategy mode and rules"
            )
        declared_actor_id = validate_actor_identifier(
            config["actor_id"], "principal config.actor_id"
        )
        if declared_actor_id != actor_id:
            raise ValueError("principal config.actor_id does not match actor_id")
        for field_name in ("preferences", "persona", "role", "facts"):
            if not isinstance(config[field_name], dict):
                raise ValueError(f"principal config.{field_name} must be an object")
        _canonical_string(
            config["system_prompt"],
            "principal config.system_prompt",
            allow_empty=True,
        )
        if not isinstance(config["objectives"], list):
            raise ValueError("principal config.objectives must be a list")
        authority = ActorAuthority.from_dict(
            config["authority"],
            actor_id=actor_id,
            label="principal.authority",
        )
        constraints = validate_actor_constraints(
            config["constraints"], label="principal.constraints"
        )
        scenario = validate_actor_scenario(config["scenario"])
        from .role_contracts import validate_principal_authority

        validate_principal_authority(
            authority,
            actor_id=actor_id,
            actions=scenario["business_actions"],
            observations=scenario["package_observations"],
        )
        if config["strategy_mode"] != "llm" and scenario["business_actions"]:
            raise ValueError("Principal business actions require an LLM strategy")
        state_config = deepcopy(config)
        state_config.pop("authority")
        state_config.pop("constraints")
        state_config["scenario"] = scenario
        actor = Actor(
            actor_id=actor_id,
            kind="principal",
            display_name=display_name,
            authority=authority,
            attributes={
                "preferences": deepcopy(config["preferences"]),
                "package_observations": deepcopy(scenario["package_observations"]),
            },
            projection=ActorProjectionScope(
                subject_refs=(actor_id,),
                area_refs=area_refs,
                organization_refs=organization_refs,
                allow_public=True,
                denied_fields=("internal_state", "verifier", "credentials"),
            ),
        )
        proactive = scenario_world_time_triggers(state_config)
        wake_at = min(
            (
                row["at_sec"]
                for row in proactive
                if row["at_sec"] > self.ctx.clock.seconds()
            ),
            default=None,
        )
        self.register_policy(
            package_app_id="principal",
            actor=actor,
            policy=(
                LLMPrincipalPolicy(self.model_for_profile(model_profile), scenario)
                if config["strategy_mode"] == "llm"
                else RulePrincipalPolicy(scenario)
            ),
            permissions=self._permissions_for("principal", authority),
            initial_state={
                **state_config,
                "active_constraints": constraints,
                "initial_constraints": deepcopy(constraints),
                "asks": [],
                "responded_message_ids": [],
                "proactive_messages": proactive,
                "sent_proactive_ids": [],
                "dialogue_history": [],
                "constraint_revisions": [],
                "fired_scenario_trigger_ids": [],
            },
            initial_wake_at_sec=wake_at,
            source_id="personal-channel",
        )
        return actor

    def model_for_profile(self, profile: str = "") -> Any:
        """The model client one actor should use, by its declared profile.

        Cached per profile so actors sharing a model share a client. The default
        profile resolves to whatever `self.model` is, which keeps a test that
        substitutes a fake client working without knowing about profiles.
        """
        normalized = str(profile or DEFAULT_ACTOR_MODEL_PROFILE).strip()
        if not normalized or normalized == DEFAULT_ACTOR_MODEL_PROFILE:
            return self.model
        cached = self._models_by_profile.get(normalized)
        if cached is None:
            cached = actor_model_client_from_env(normalized)
            self._models_by_profile[normalized] = cached
        return cached

    def ask(
        self,
        actor_id: str,
        message: str,
        *,
        request_id: str,
        _event_type: str = "UserMessageDelivered",
        allow_no_reply: bool = False,
        classify: bool = False,
    ) -> dict[str, Any]:
        """Commit one identified speech act or return its already committed reply.

        Callers use the native request identity. Repeating the words with a new
        identity is a new interaction; a transport retry must retain identity.
        The caller owns the World lifecycle gate throughout this operation.
        """
        if type(allow_no_reply) is not bool:
            raise ValueError("allow_no_reply must be a boolean")
        if type(classify) is not bool or (classify and not allow_no_reply):
            raise ValueError("reply classification requires an optional reply")
        request = DialogueRequest(
            request_id,
            actor_id,
            message,
            allow_empty=allow_no_reply,
            classify=classify,
        )
        with self._runtime_lock:
            if request_id in self.questions:
                raise DialogueRequestError(
                    "asynchronous question cannot change its delivery channel",
                    conflict=True,
                )
            replay = request.replay(self.dialogue_receipts)
        if replay is not None:
            return replay
        registration = next(
            (
                item
                for item in self.registry.registrations()
                if item.actor.actor_id == request.actor_id
                and item.policy.manifest.subscribes_to("UserMessageDelivered")
            ),
            None,
        )
        if registration is None:
            raise KeyError(f"actor {request.actor_id!r} cannot receive user messages")
        if getattr(registration.policy, "external_inference", False):
            self._finish_actor_queue(registration.key)
        failure = self.participants.failure(registration)
        if failure:
            raise ActorModelError(failure["message"], code=failure["error_code"])
        with self._runtime_lock:
            event = ActorEventView(
                type=_event_type,
                payload={
                    "message": request.message,
                    **({"allow_no_reply": True} if allow_no_reply else {}),
                    **({"classify_reply": True} if classify else {}),
                },
                at_sec=self.ctx.clock.seconds(),
                datetime=self.ctx.clock.iso(),
                event_id=request.event_id,
            )
            self._interaction_sequence += 1
            invocation = self.host.prepare(registration, event)
        while True:
            try:
                if self.participants.uses(registration.policy):
                    future = self._start_inference(invocation)
                    while not future.done():
                        self.participants.changed.clear()
                        self.participants.drain()
                        if not future.done() and self.participants.requests.empty():
                            self.participants.changed.wait(timeout=0.1)
                    self.participants.drain()
                    outcome = self._finish_inference(future.result())
                else:
                    outcome = self.host.evaluate(invocation)
                committed = self._apply(outcome, dialogue_request=request)
            except ActorModelError as error:
                with self._runtime_lock:
                    self._corrections.pop(registration.key, None)
                failure = error.failure()
                self._record_failure(
                    policy_id=registration.policy.manifest.policy_id,
                    actor_id=request.actor_id,
                    trigger=event,
                    error_code=error.code,
                    error=error,
                    status=failure["status"],
                    phase=failure["phase"],
                    owner=failure["owner"],
                )
                raise
            except BaseException:
                with self._runtime_lock:
                    self._corrections.pop(registration.key, None)
                raise
            if committed:
                break
            if registration.key not in self._corrections:
                raise ActorDecisionRejected("Actor decision was not committed")
            invocation = self.host.prepare(registration, event)
        response = request.replay(self.dialogue_receipts)
        if response is None:
            raise RuntimeError("Actor committed without its dialogue receipt")
        return response

    def ask_async(
        self,
        actor_id: str,
        message: str,
        *,
        request_id: str,
    ) -> dict[str, Any]:
        """Queue one user-simulator turn and return a durable pending receipt."""
        request = DialogueRequest(
            request_id,
            actor_id,
            message,
            deliver_via_outbox=True,
        )
        registration = next(
            (
                item
                for item in self.registry.registrations()
                if item.actor.actor_id == request.actor_id
                and item.policy.manifest.subscribes_to("UserMessageDelivered")
            ),
            None,
        )
        if registration is None:
            raise KeyError(f"actor {request.actor_id!r} cannot receive user messages")
        trigger_config = next(
            (
                row
                for row in registration.state["scenario"]["triggers"]
                if row["type"] == "incoming_message"
                and row["event_type"] == "UserMessageDelivered"
            ),
            {},
        )
        reply_probability = float(trigger_config.get("reply_probability", 1.0))
        reply_roll = (
            int.from_bytes(
                hashlib.sha256(
                    f"{request.actor_id}\0{request.request_id}".encode()
                ).digest()[:8],
                "big",
            )
            / 2**64
        )
        ignore = reply_roll > reply_probability
        asked_at = self.ctx.clock.seconds()
        expires_after = trigger_config.get("expires_after_sec")
        expires_at = asked_at + expires_after if expires_after is not None else None
        with self._runtime_lock:
            self._expire_questions(asked_at)
            previous = self.questions.get(request.request_id)
            if previous is not None:
                if (
                    previous["actor_id"] != request.actor_id
                    or previous["question"] != request.message
                    or previous["digest"] != request.digest
                ):
                    raise DialogueRequestError(
                        "question identity was reused with different content or actor",
                        conflict=True,
                    )
                return self._question_response(previous)
            if request.request_id in self.dialogue_receipts:
                raise DialogueRequestError(
                    "dialogue identity already belongs to another delivery channel",
                    conflict=True,
                )
            self.questions[request.request_id] = {
                "question_id": request.request_id,
                "actor_id": request.actor_id,
                "question": request.message,
                "digest": request.digest,
                "event_id": request.event_id,
                "asked_at_sec": asked_at,
                "expires_at_sec": expires_at,
                "state": "IGNORED" if ignore else "PENDING",
                "reply_due_at_sec": None,
                "reply_text": None,
                "answered_at_sec": asked_at if ignore else None,
                "message_id": None,
            }
            # The native question tool that asked waits for this answer.
            self._tool_held_questions.add(request.request_id)
            self._persistence_revision += 1
            self._interaction_sequence += 1
            self._persistence_revision += 1
            event = (
                None
                if ignore
                else ActorEventView(
                    type="UserMessageDelivered",
                    payload={
                        "message": request.message,
                        "question_id": request.request_id,
                        "allow_no_reply": True,
                    },
                    at_sec=asked_at,
                    datetime=self.ctx.clock.iso(),
                    event_id=request.event_id,
                )
            )
        if event is not None:
            self._enqueue_event(registration, event)
            if getattr(registration.policy, "external_inference", False):
                self._schedule_available()
        with self._runtime_lock:
            return self._question_response(self.questions[request.request_id])

    def _question_response(self, question: dict[str, Any]) -> dict[str, Any]:
        """The question's state for the native tool that asked it (v3.6 I-21).

        No platform prose is returned. The controller fills an answered tool
        result with ``reply`` and otherwise waits; a reply not yet due is still
        PENDING, so a delayed reply never leaks before its World time.
        """
        status = question["state"]
        if (
            status == "ANSWERED"
            and self.ctx.clock.seconds() < question["reply_due_at_sec"]
        ):
            status = "PENDING"
        return {
            "question_id": question["question_id"],
            "status": status,
            "reply": question["reply_text"] if status == "ANSWERED" else None,
        }

    def question_status(self, question_id: str) -> dict[str, Any]:
        with self._runtime_lock:
            question = self.questions.get(question_id)
            if question is None:
                raise KeyError(f"unknown question {question_id!r}")
            return self._question_response(question)

    def deliver_question_answer(self, question_id: str) -> dict[str, Any]:
        """The tool result carried this answer: never deliver it again."""
        from .questions import TOOL_DELIVERED

        with self._runtime_lock:
            question = self.questions.get(question_id)
            if question is None:
                raise KeyError(f"unknown question {question_id!r}")
            response = self._question_response(question)
            if response["status"] != "ANSWERED":
                raise ValueError("question has no answer due for its tool result")
            message = next(
                row
                for row in self.message_outbox
                if row["message_id"] == question["message_id"]
            )
            if message["status"] == "pending":
                message["status"] = TOOL_DELIVERED
                self._persistence_revision += 1
            elif message["status"] != TOOL_DELIVERED:
                raise ValueError("question answer was already delivered as a message")
            if question_id in self._tool_held_questions:
                self._tool_held_questions.discard(question_id)
                self._persistence_revision += 1
            return response

    def release_question(self, question_id: str) -> dict[str, Any]:
        """The native tool stopped waiting (window ended): no tool claims it.

        A later or already-written answer is then an ordinary user message.
        Idempotent; the question's durable record is unchanged.
        """
        with self._runtime_lock:
            if question_id not in self.questions:
                raise KeyError(f"unknown question {question_id!r}")
            if question_id in self._tool_held_questions:
                self._tool_held_questions.discard(question_id)
                self._persistence_revision += 1
            return self._question_response(self.questions[question_id])

    def tool_holds(self) -> dict[str, int]:
        """Question id -> world second its hold lapses (for the durable store)."""
        with self._runtime_lock:
            return {
                question_id: self.questions[question_id]["asked_at_sec"]
                + TOOL_HOLD_LIMIT_SEC
                for question_id in sorted(self._tool_held_questions)
                if question_id in self.questions
            }

    def _held_for_tool(self, row: dict[str, Any]) -> bool:
        question_id = row.get("question_id")
        if question_id is None or question_id not in self._tool_held_questions:
            return False
        # Fallback if the tool never releases (controller lost): the window is
        # paced at real time, so a world-time bound past it frees the answer.
        question = self.questions.get(question_id)
        if (
            question is None
            or self.ctx.clock.seconds() - question["asked_at_sec"]
            > TOOL_HOLD_LIMIT_SEC
        ):
            self._tool_held_questions.discard(question_id)
            self._persistence_revision += 1
            return False
        return True

    def _question_request_for_event(self, event: ActorEventView):
        with self._runtime_lock:
            question = next(
                (
                    row
                    for row in self.questions.values()
                    if row["event_id"] == event.event_id
                ),
                None,
            )
        if question is None:
            return None
        return DialogueRequest(
            question["question_id"],
            question["actor_id"],
            question["question"],
            deliver_via_outbox=True,
        )

    def ingest_observation(
        self,
        *,
        actor_id: str,
        topic: str,
        payload: dict[str, Any],
        source_id: str,
        delay_sec: int = 0,
        ttl_sec: int = 86400,
    ) -> tuple[str, ...]:
        """Ingress for trajectory, desktop, or sensor adapters.

        The adapter supplies an actor-scoped observation, never World truth.
        Each policy for that actor receives its own immutable projection.
        """
        observation_ids = []
        for registration in self.registry.registrations():
            if (
                registration.actor.actor_id != actor_id
                or not registration.policy.manifest.subscribes_to(topic)
            ):
                continue
            observation_ids.append(
                self.ctx.kernel.projections.publish_observation(
                    consumer_id=self._consumer_ids[registration.key],
                    actor_id=actor_id,
                    topic=topic,
                    payload=payload,
                    source_id=source_id,
                    delay_sec=delay_sec,
                    ttl_sec=ttl_sec,
                )
            )
        return tuple(observation_ids)

    def configure_declared(self, declaration: dict[str, Any] | None) -> None:
        """Install Task Package actor members through a closed policy registry."""
        from ..task_package.actor_scenario_schema import validate_actor_scenario
        from .harness_policy import LLMServicePolicy
        from .protocol import ActorProjectionScope
        from .service import RuleBasedServicePolicy

        value = deepcopy(
            _exact_object(
                declaration,
                {"schema_id", "principal", "members", "model_profiles"},
                "actors",
            )
        )
        if value["schema_id"] != "lifeworld.actors":
            raise ValueError("actors requires the current schema_id")
        if not isinstance(value["principal"], dict):
            raise ValueError("actors.principal must be an object")
        # Which logical model plays each actor. Absent for a declaration built by
        # hand in a test, in which case every actor uses the default.
        model_profiles = value["model_profiles"]
        if not isinstance(model_profiles, dict):
            raise ValueError("actors.model_profiles must be an object")
        rows = value["members"]
        if not isinstance(rows, list):
            raise ValueError("actors.members must be a list")
        member_fields = {
            "actor_id",
            "kind",
            "display_name",
            "attributes",
            "projection",
            "policy",
            "source_id",
            "authority",
            "constraints",
        }
        projection_fields = {
            "subject_refs",
            "area_refs",
            "jurisdiction_refs",
            "organization_refs",
            "institution_refs",
            "route_refs",
            "resource_patterns",
            "allow_public",
            "allowed_fields",
            "denied_fields",
        }
        for index, raw_row in enumerate(rows):
            row = _exact_object(raw_row, member_fields, f"actors.members[{index}]")
            actor_id = validate_actor_identifier(
                row["actor_id"], f"actors.members[{index}].actor_id"
            )
            kind = validate_actor_identifier(row["kind"], f"{actor_id}.kind")
            raw_policy = row["policy"]
            if not isinstance(raw_policy, dict):
                raise ValueError(f"{actor_id}.policy must be an object")
            if "type" not in raw_policy:
                raise ValueError(f"{actor_id}.policy is missing type")
            policy_type = _canonical_string(
                raw_policy["type"], f"{actor_id}.policy.type"
            )
            if policy_type == "llm_service":
                policy_fields = {
                    "type",
                    "system_prompt",
                    "persona",
                    "role",
                    "facts",
                    "objectives",
                    "scenario",
                }
            elif policy_type == "rule_based_service":
                policy_fields = {"type", "rules"}
            else:
                raise ValueError(
                    f"{actor_id}: unsupported actor policy {policy_type!r}"
                )
            policy = _exact_object(
                raw_policy,
                policy_fields,
                f"{actor_id}.policy",
            )
            projection = _exact_object(
                row["projection"], projection_fields, f"{actor_id}.projection"
            )
            if not isinstance(projection["allow_public"], bool):
                raise ValueError(
                    f"{actor_id}.projection.allow_public must be a boolean"
                )
            authority = ActorAuthority.from_dict(
                row["authority"],
                actor_id=actor_id,
                label=f"{actor_id}.authority",
            )
            constraints = validate_actor_constraints(
                row["constraints"], label=f"{actor_id}.constraints"
            )
            if not isinstance(row["attributes"], dict):
                raise ValueError(f"{actor_id}.attributes must be an object")
            source_id = _canonical_string(row["source_id"], f"{actor_id}.source_id")
            actor = Actor(
                actor_id=actor_id,
                kind=kind,
                display_name=row["display_name"],
                authority=authority,
                attributes=deepcopy(row["attributes"]),
                projection=ActorProjectionScope(
                    subject_refs=_declared_tuple(
                        projection["subject_refs"],
                        f"{actor_id}.projection.subject_refs",
                    ),
                    area_refs=_declared_tuple(
                        projection["area_refs"],
                        f"{actor_id}.projection.area_refs",
                    ),
                    jurisdiction_refs=_declared_tuple(
                        projection["jurisdiction_refs"],
                        f"{actor_id}.projection.jurisdiction_refs",
                    ),
                    organization_refs=_declared_tuple(
                        projection["organization_refs"],
                        f"{actor_id}.projection.organization_refs",
                    ),
                    institution_refs=_declared_tuple(
                        projection["institution_refs"],
                        f"{actor_id}.projection.institution_refs",
                    ),
                    route_refs=_declared_tuple(
                        projection["route_refs"],
                        f"{actor_id}.projection.route_refs",
                    ),
                    resource_patterns=_declared_tuple(
                        projection["resource_patterns"],
                        f"{actor_id}.projection.resource_patterns",
                    ),
                    allow_public=projection["allow_public"],
                    allowed_fields=_declared_tuple(
                        projection["allowed_fields"],
                        f"{actor_id}.projection.allowed_fields",
                    ),
                    denied_fields=_declared_tuple(
                        projection["denied_fields"],
                        f"{actor_id}.projection.denied_fields",
                    ),
                ),
            )
            if policy_type == "llm_service":
                _canonical_string(
                    policy["system_prompt"],
                    f"{actor_id}.policy.system_prompt",
                )
                for field_name in ("role", "facts", "persona"):
                    if not isinstance(policy[field_name], dict):
                        raise ValueError(
                            f"{actor_id}.policy.{field_name} must be an object"
                        )
                if not isinstance(policy["objectives"], list):
                    raise ValueError(f"{actor_id}.policy.objectives must be a list")
                policy["scenario"] = validate_actor_scenario(policy["scenario"])
                proactive = scenario_world_time_triggers(policy)
                rules = []
            else:
                rules = policy["rules"]
                if not isinstance(rules, list):
                    raise ValueError(f"{actor_id}.policy.rules must be a list")
                for rule_index, rule in enumerate(rules):
                    rule_label = f"{actor_id}.policy.rules[{rule_index}]"
                    rule = _exact_object(
                        rule,
                        {
                            "keywords",
                            "body",
                            "subject",
                            "delivery_delay_sec",
                        },
                        rule_label,
                    )
                    _declared_strings(rule["keywords"], f"{rule_label}.keywords")
                    _canonical_string(rule["body"], f"{rule_label}.body")
                    _canonical_string(
                        rule["subject"],
                        f"{rule_label}.subject",
                        allow_empty=True,
                    )
                    _declared_int(
                        rule["delivery_delay_sec"],
                        f"{rule_label}.delivery_delay_sec",
                        maximum=86400,
                    )
                proactive = []
            self.register_policy(
                package_app_id="actor-runtime",
                actor=actor,
                policy=(
                    LLMServicePolicy(
                        self.model_for_profile(
                            str(model_profiles.get(actor_id, "") or "")
                        ),
                        policy["scenario"],
                    )
                    if policy_type == "llm_service"
                    else RuleBasedServicePolicy()
                ),
                permissions=self._permissions_for("actor-runtime", authority),
                initial_state={
                    **deepcopy(policy),
                    "active_constraints": constraints,
                    "rules": deepcopy(rules),
                    "responded_message_ids": [],
                    "sent_proactive_ids": [],
                    "proactive_messages": proactive,
                    "dialogue_history": [],
                    "fired_scenario_trigger_ids": [],
                },
                initial_wake_at_sec=min(
                    (
                        item["at_sec"]
                        for item in proactive
                        if item["at_sec"] > self.ctx.clock.seconds()
                    ),
                    default=None,
                ),
                source_id=source_id,
            )

    def install_signal_binding(self, declaration: dict[str, Any]):
        if not isinstance(declaration, dict):
            raise ValueError("actor signal binding must be an object")
        if "consumer" not in declaration:
            raise ValueError("actor signal binding is missing consumer")
        consumer = _exact_object(
            declaration["consumer"],
            {
                "kind",
                "ref",
                "organization_ref",
                "institution_ref",
                "policy_ref",
            },
            "actor signal binding consumer",
        )
        if consumer["kind"] != "actor_policy":
            raise ValueError("actor signal binding consumer.kind must be actor_policy")
        consumer_ref = validate_actor_identifier(
            consumer["ref"], "actor signal binding consumer.ref"
        )
        matches = []
        for registration in self.registry.registrations():
            consumer_id = self._consumer_ids[registration.key]
            if consumer_ref in {
                registration.policy.manifest.policy_id,
                registration.actor.actor_id,
                consumer_id,
            }:
                matches.append(registration)
        if len(matches) != 1:
            raise ValueError(
                f"actor binding consumer.ref {consumer_ref!r} must resolve "
                f"to exactly one actor policy registration; got {len(matches)}"
            )
        registration = matches[0]
        actor = registration.actor
        scope = actor.projection
        optional_refs = {}
        for field_name in (
            "organization_ref",
            "institution_ref",
            "policy_ref",
        ):
            field_value = consumer[field_name]
            if field_value is not None:
                field_value = _canonical_string(
                    field_value,
                    f"actor signal binding consumer.{field_name}",
                )
            optional_refs[field_name] = field_value or ""
        organization_ref = optional_refs["organization_ref"]
        institution_ref = optional_refs["institution_ref"]
        policy_ref = optional_refs["policy_ref"]
        if organization_ref and organization_ref not in scope.organization_refs:
            raise ValueError(
                f"actor binding organization_ref {organization_ref!r} is not "
                "present in the actor projection scope"
            )
        if institution_ref and institution_ref not in scope.institution_refs:
            raise ValueError(
                f"actor binding institution_ref {institution_ref!r} is not "
                "present in the actor projection scope"
            )
        if policy_ref and policy_ref != registration.policy.manifest.policy_id:
            raise ValueError(
                f"actor binding policy_ref {policy_ref!r} does not match "
                f"{registration.policy.manifest.policy_id!r}"
            )
        if "projection" not in declaration:
            raise ValueError("actor signal binding is missing projection")
        projection = declaration["projection"]
        if not isinstance(projection, dict):
            raise ValueError("actor signal binding projection must be an object")
        if "target_view_key" not in projection:
            raise ValueError(
                "actor signal binding projection is missing target_view_key"
            )
        target_view_key = validate_actor_identifier(
            projection["target_view_key"],
            "actor signal binding projection.target_view_key",
        )
        if target_view_key not in registration.policy.manifest.observation_topics:
            raise ValueError(
                f"actor binding target_view_key {target_view_key!r} is not an "
                "explicit policy observation topic"
            )
        derived_scope = {
            "subject_refs": tuple(dict.fromkeys((actor.actor_id, *scope.subject_refs))),
            "area_refs": scope.area_refs,
            "jurisdiction_refs": scope.jurisdiction_refs,
            "organization_refs": scope.organization_refs,
            "institution_refs": scope.institution_refs,
            "route_refs": scope.route_refs,
            "resource_patterns": scope.resource_patterns,
        }
        attributes = actor.attributes
        return self.ctx.kernel.projections.install_binding(
            declaration,
            consumer_id=self._consumer_ids[registration.key],
            actor_id=actor.actor_id,
            role_refs=_optional_attribute_strings(
                attributes, "role_refs", f"{actor.actor_id}.attributes"
            ),
            authority_permissions=_optional_attribute_strings(
                attributes,
                "authority_permissions",
                f"{actor.actor_id}.attributes",
            ),
            derived_scope=derived_scope,
        )

    def next_wakeup_sec(self, now_sec: int) -> int | None:
        with self._runtime_lock:
            host = self.host.next_wakeup_sec(now_sec)
            values = [
                row["resume_at_sec"]
                for row in self._deferred.values()
                if row["blocked_on"] is None
                and row["resume_at_sec"] is not None
                and row["resume_at_sec"] > now_sec
            ]
            if host is not None:
                values.append(host)
            values.extend(
                due
                for key, queue in self._event_queues.items()
                if key not in self._inflight
                for event in queue
                if (due := self._event_ready_at(self.registry.get(*key), event))
                > now_sec
            )
            # These deadlines are derived from the durable question/outbox
            # journal, so restore preserves them without replaying inference.
            values.extend(
                row["deliver_after_sec"]
                for row in self.message_outbox
                if row["status"] == "pending" and row["deliver_after_sec"] > now_sec
            )
            values.extend(
                row["expires_at_sec"]
                for row in self.questions.values()
                if row["expires_at_sec"] is not None
                and row["expires_at_sec"] > now_sec
                and (
                    row["state"] == "PENDING"
                    or row["state"] == "ANSWERED"
                    and row["reply_due_at_sec"] >= row["expires_at_sec"]
                )
            )
            return min(values, default=None)

    def _release_pending_timer(
        self,
        *,
        policy_id: str,
        actor_id: str,
        trigger: ActorEventView | None,
    ) -> None:
        with self._runtime_lock:
            self.host.release_pending_timer(
                policy_id=policy_id,
                actor_id=actor_id,
                trigger=trigger,
            )

    def _enqueue_event(self, registration, event: ActorEventView) -> None:
        with self._runtime_lock:
            if self.participants.failure(registration):
                return
            key = registration.key
            now = self.ctx.clock.seconds()
            available = next_available(registration.actor, self.ctx.clock, now)
            if key not in self._inflight and (
                key in self._deferred or available is None or available > now
            ):
                queued = self._event_queues.pop(key, [])
                deferred.defer(self, registration, [*queued, event])
                return
            queue = self._event_queues.setdefault(key, [])
            if event.event_id and any(e.event_id == event.event_id for e in queue):
                return
            queue.append(event)
            self._persistence_revision += 1

    def _defer_dependency(self, registration, event, error):
        key = registration.key
        queued = self._event_queues.pop(key, [])
        deferred.defer(self, registration, [event, *queued], blocked_on=error)
        self._append_failure(
            dict(
                policy_id=key[0],
                actor_id=key[1],
                trigger=event.event_id,
                correlation_id=error.incident_id,
                error_code=error.code,
                error_type=type(error).__name__,
                message=str(error),
                status="ACTOR_DEPENDENCY_UNAVAILABLE",
                phase="actor_service_call",
                owner=error.instance_id,
                world_mutated=False,
            )
        )

    def _mark_ready(self, key: tuple[str, str], future: Future) -> None:
        with self._runtime_lock:
            self._ready.append((key, future))
            self.participants.changed.set()

    def _schedule_available(self) -> int:
        scheduled = 0
        with self._runtime_lock:
            # FIFO admission by ready queue, with one call per actor and no
            # unbounded executor backlog ahead of newly ready actors.
            for key in list(self._event_queues):
                registration = self.registry.get(*key)
                if self.participants.failure(registration):
                    self._event_queues.pop(key, None)
                    continue
                queue = self._event_queues.get(key) or []
                if key in self._inflight or not queue:
                    continue
                external = getattr(registration.policy, "external_inference", False)
                if external and len(self._inflight) >= 4:
                    continue
                now = self.ctx.clock.seconds()
                index = next(
                    (
                        i
                        for i, event in enumerate(queue)
                        if self._event_ready_at(registration, event) <= now
                    ),
                    None,
                )
                if index is None:
                    continue
                available = next_available(registration.actor, self.ctx.clock, now)
                if available is None or available > now:
                    deferred.defer(self, registration, self._event_queues.pop(key))
                    continue
                # Keep the active invocation at the head for commit_ready;
                # other messages retain their own deadlines and identities.
                event = queue.pop(index)
                queue.insert(0, event)
                try:
                    invocation = self.host.prepare(registration, event)
                    if external:
                        future = self._start_inference(invocation)
                        self._inflight[key] = future
                        future.add_done_callback(
                            lambda completed, actor_key=key: self._mark_ready(
                                actor_key, completed
                            )
                        )
                    else:
                        queue.pop(0)
                        self._event_queues.pop(key)
                        if queue:
                            self._event_queues[key] = queue
                        self._apply(self.host.evaluate(invocation))
                except ComponentUnavailable as error:
                    self._defer_dependency(registration, event, error)
                    continue
                except Exception as error:
                    if self.ctx.kernel.faulted:
                        raise
                    # Preparation failures are owned and retired just like a
                    # rejected policy; a broken source must not spin the clock.
                    queue = self._event_queues.get(key, [])
                    if queue and queue[0] is event:
                        queue.pop(0)
                    if not queue:
                        self._event_queues.pop(key, None)
                    denied = isinstance(error, ActorDecisionRejected)
                    self._record_failure(
                        policy_id=key[0],
                        actor_id=key[1],
                        trigger=event,
                        error_code="actor_decision_denied"
                        if denied
                        else "actor_policy_failed",
                        error=error,
                        status="ACTOR_DECISION_DENIED"
                        if denied
                        else "ACTOR_POLICY_FAILED",
                        phase="actor_decision_validation"
                        if denied
                        else "actor_inference",
                        owner="actor_policy",
                    )
                scheduled += 1
        return scheduled

    def _record_failure(
        self,
        *,
        policy_id: str,
        actor_id: str,
        trigger: ActorEventView | None,
        error_code: str,
        status: str,
        phase: str,
        owner: str,
        error: BaseException | None = None,
        message: str = "",
        correlation_id: str = "",
        world_mutated: bool = False,
    ) -> None:
        world_mutated = world_mutated or any(
            row["policy_id"] == policy_id
            and row["actor_id"] == actor_id
            and row["audit"].get("trigger_event_id")
            == (trigger.event_id if trigger else None)
            and row["audit"].get("world_mutated") is True
            for row in self.interactions
        )
        failure = {
            "policy_id": policy_id,
            "actor_id": actor_id,
            "trigger": trigger.event_id if trigger is not None else "",
            "correlation_id": correlation_id,
            "error_code": error_code,
            "error_type": type(error).__name__ if error is not None else "",
            "message": (message or (str(error) if error is not None else error_code))[
                :500
            ],
            "status": status,
            "phase": phase,
            "owner": owner,
            "world_mutated": world_mutated,
        }
        if error is not None and hasattr(error, "transport_attempts"):
            failure["transport_attempts"] = deepcopy(error.transport_attempts)
        if (policy_id, actor_id) in self._corrections:
            failure["commit_rejections"] = deepcopy(
                self._corrections[(policy_id, actor_id)]
            )
        with self._runtime_lock:
            self._corrections.pop((policy_id, actor_id), None)
            if trigger is not None:
                for question in self.questions.values():
                    if (
                        question["event_id"] == trigger.event_id
                        and question["state"] == "PENDING"
                    ):
                        question["state"] = "EXPIRED"
                        question["answered_at_sec"] = self.ctx.clock.seconds()
            self.host.fail_timer(
                policy_id=policy_id, actor_id=actor_id, trigger=trigger
            )
            self._append_failure(failure)
            registration = self.registry.get(policy_id, actor_id)
            if self.participants.uses(registration.policy):
                self.participants.retire(registration, failure)
            self._persistence_revision += 1

    def commit_ready(self) -> int:
        """Commit completed inference results under the caller's World lock."""
        tool_count = self.participants.drain()
        with self._runtime_lock:
            ready = self._ready
            self._ready = []
        completed = 0
        for key, future in ready:
            with self._runtime_lock:
                current = self._inflight.get(key)
                if current is not future:
                    continue
                self._inflight.pop(key, None)
                queue = self._event_queues.get(key) or []
                event = queue.pop(0) if queue else None
                self._event_queues.pop(key, None)
                if queue:
                    self._event_queues[key] = queue
            try:
                outcome = self._finish_inference(future.result())
                self._apply(outcome)
            except ComponentUnavailable as error:
                with self._runtime_lock:
                    self._defer_dependency(self.registry.get(*key), event, error)
            except ActorModelError as error:
                self._release_pending_timer(
                    policy_id=key[0], actor_id=key[1], trigger=event
                )
                self._record_failure(
                    policy_id=key[0],
                    actor_id=key[1],
                    trigger=event,
                    error_code=error.code,
                    error=error,
                    status=error.failure()["status"],
                    phase=error.failure()["phase"],
                    owner=error.failure()["owner"],
                )
            except ActorDecisionRejected as error:
                self._release_pending_timer(
                    policy_id=key[0],
                    actor_id=key[1],
                    trigger=event,
                )
                self._record_failure(
                    policy_id=key[0],
                    actor_id=key[1],
                    trigger=event,
                    error_code="actor_decision_denied",
                    error=error,
                    status="ACTOR_DECISION_DENIED",
                    phase="actor_decision_validation",
                    owner="actor_policy",
                )
            except Exception as error:  # noqa: BLE001
                if self.ctx.kernel.faulted:
                    raise
                if not self.ctx.kernel.faulted:
                    self._release_pending_timer(
                        policy_id=key[0],
                        actor_id=key[1],
                        trigger=event,
                    )
                    self._record_failure(
                        policy_id=key[0],
                        actor_id=key[1],
                        trigger=event,
                        error_code="actor_policy_failed",
                        error=error,
                        status="ACTOR_POLICY_FAILED",
                        phase="actor_inference",
                        owner="actor_policy",
                    )
            completed += 1
        return tool_count + completed + self._schedule_available()

    def has_pending_inference(self) -> bool:
        with self._runtime_lock:
            return bool(
                self._inflight
                or self._ready
                or any(
                    self._event_ready_at(self.registry.get(*key), event)
                    <= self.ctx.clock.seconds()
                    for key, queue in self._event_queues.items()
                    for event in queue
                )
            )

    @staticmethod
    def _event_ready_at(registration, event):
        timing = getattr(registration.policy, "ready_at_sec", None)
        # Policies that do not declare native trigger timing keep the existing
        # immediate admission contract.  Native policies opt into durable
        # readiness through ``ready_at_sec`` above.
        return timing(registration.state, event) if callable(timing) else 0

    def _start_inference(self, invocation):
        registration = self.registry.get(invocation.policy_id, invocation.actor_id)
        if self.participants.uses(registration.policy):
            request = self.participants.prepare(invocation)
            return self._executor.submit(self.participants.run, invocation, request)
        return self._executor.submit(self.host.evaluate, invocation)

    def _finish_inference(self, result):
        from .participant_runtime import ParticipantCompletion

        return (
            self.participants.finish(result)
            if isinstance(result, ParticipantCompletion)
            else result
        )

    def wait_for_pending_inference(self) -> bool:
        """Wake for a tool request or a completed turn; never commit off-thread."""
        self.participants.changed.clear()
        with self._runtime_lock:
            pending = bool(self._inflight)
            ready = bool(self._ready) or not self.participants.requests.empty()
        if pending and not ready:
            self.participants.changed.wait(timeout=1)
        return pending

    def _finish_actor_queue(self, key: tuple[str, str]) -> None:
        """Synchronously drain one actor before ask_user updates its state."""
        while True:
            self.commit_ready()
            with self._runtime_lock:
                future = self._inflight.get(key)
                registration = self.registry.get(*key)
                queued = any(
                    self._event_ready_at(registration, event)
                    <= self.ctx.clock.seconds()
                    for event in self._event_queues.get(key, [])
                )
            if future is None:
                if not queued:
                    return
                self._schedule_available()
                continue
            self.wait_for_pending_inference()
            self.commit_ready()

    def poll(self, now_sec: int) -> int:
        self._expire_questions(now_sec)
        with self._runtime_lock:
            deferred.resume(self, now_sec)
        completed = self.commit_ready()
        enqueued = 0
        with self._runtime_lock:
            due = self.host.take_due(now_sec, self.ctx.clock.iso())
        for registration, event in due:
            self._enqueue_event(registration, event)
            enqueued += 1
        for registration in self.registry.registrations():
            consumer_id = self._consumer_ids[registration.key]
            for observation in self.ctx.kernel.projections.consume_inbox(consumer_id):
                metadata = _exact_object(
                    observation.pop("_observation"),
                    {
                        "observation_id",
                        "topic",
                        "source_id",
                        "truth_at_sec",
                        "published_at_sec",
                        "delivered_at_sec",
                        "expires_at_sec",
                        "authority",
                        "confidence",
                        "stale",
                    },
                    "Actor observation metadata",
                )
                topic = _canonical_string(
                    metadata["topic"], "Actor observation metadata.topic"
                )
                observation_id = validate_actor_identifier(
                    metadata["observation_id"],
                    "Actor observation metadata.observation_id",
                )
                _canonical_string(
                    metadata["source_id"],
                    "Actor observation metadata.source_id",
                )
                truth_at_sec = _declared_int(
                    metadata["truth_at_sec"],
                    "Actor observation metadata.truth_at_sec",
                )
                _declared_int(
                    metadata["published_at_sec"],
                    "Actor observation metadata.published_at_sec",
                )
                _declared_int(
                    metadata["delivered_at_sec"],
                    "Actor observation metadata.delivered_at_sec",
                )
                expires_at_sec = metadata["expires_at_sec"]
                if expires_at_sec is not None:
                    _declared_int(
                        expires_at_sec,
                        "Actor observation metadata.expires_at_sec",
                    )
                for score_name in ("authority", "confidence"):
                    score = metadata[score_name]
                    if (
                        isinstance(score, bool)
                        or not isinstance(score, (int, float))
                        or not 0 <= score <= 1
                    ):
                        raise ValueError(
                            f"Actor observation metadata.{score_name} "
                            "must be a number in [0, 1]"
                        )
                if not isinstance(metadata["stale"], bool):
                    raise ValueError(
                        "Actor observation metadata.stale must be a boolean"
                    )
                if not registration.policy.manifest.subscribes_to(topic):
                    raise RuntimeError(
                        f"{registration.policy.manifest.policy_id}: received undeclared "
                        f"actor observation topic {topic!r}"
                    )
                event = ActorEventView(
                    type=topic,
                    payload=observation,
                    at_sec=truth_at_sec,
                    datetime=self.ctx.clock.iso_at(truth_at_sec),
                    event_id=observation_id,
                )
                self._enqueue_event(registration, event)
                enqueued += 1
        return completed + max(enqueued, self._schedule_available())

    def _expire_questions(self, now_sec: int) -> None:
        with self._runtime_lock:
            changed = False
            for question in self.questions.values():
                if (
                    question["expires_at_sec"] is not None
                    and question["expires_at_sec"] <= now_sec
                    and (
                        question["state"] == "PENDING"
                        or question["state"] == "ANSWERED"
                        and question["reply_due_at_sec"] >= question["expires_at_sec"]
                    )
                ):
                    if question["state"] == "ANSWERED":
                        # v3.6 I-21: a reply due after the question's window is
                        # an ordinary later message; the question itself stays
                        # answered (the window only governs the tool result).
                        continue
                    question["state"] = "EXPIRED"
                    question["answered_at_sec"] = now_sec
                    changed = True
            if changed:
                self._persistence_revision += 1

    def append_agent_trajectory(
        self,
        events: list[dict[str, Any]],
        *,
        source_id: str,
        world_sec: int | None = None,
    ) -> dict[str, int]:
        """Append the prefix of observations inside one committed World cut.

        Native ingress supplies its durable cut while business settlement may be
        in progress. Serialized non-native callers use the World clock. Later
        observations are deferred, never stored ahead of a recoverable cut; the
        caller resubmits them once a later cut is committed.
        """
        cut = self.ctx.clock.seconds() if world_sec is None else world_sec
        if type(cut) is not int or cut < 0:
            raise ValueError("trajectory requires a committed World second")
        observations = self._validate_observations(events)
        admitted = 0
        for row in observations:
            if self._observation_offset_us(row) >= (cut + 1) * 1_000_000:
                break
            admitted += 1
        result = self.trajectory.append(
            observations[:admitted], source_id=source_id, ingested_world_sec=cut
        )
        return {**result, "deferred": len(observations) - admitted}

    def _observation_offset_us(self, row) -> int:
        observed = datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))
        delta = observed - self.ctx.clock.epoch
        return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds

    def _validate_observations(self, events):
        if type(events) is not list:
            raise ValueError("Agent observations must be a list")
        observations = [self.trajectory.validate_observation(row) for row in events]
        if any(self._observation_offset_us(row) < 0 for row in observations):
            raise ValueError("Agent observation precedes the World timeline")
        return observations

    def _validate_observation_times(self, events):
        observations = self._validate_observations(events)
        # Native work can progress within the current whole World second.
        # It cannot have produced an observation in a future business second.
        limit = (self.ctx.clock.seconds() + 1) * 1_000_000
        if any(self._observation_offset_us(row) >= limit for row in observations):
            raise ValueError(
                "Agent observation is outside the committed World timeline"
            )
        return observations

    def _views(self, manifest, actor, event):
        private_collections = _optional_attribute_strings(
            actor.attributes,
            "private_data_collections",
            f"{actor.actor_id}.attributes",
        )
        organization_private = {}
        organization_ref = _optional_attribute_string(
            actor.attributes,
            "organization_ref",
            f"{actor.actor_id}.attributes",
        )
        if private_collections and organization_ref:
            organization_private = self.ctx.get_system("organizations").private_view(
                (organization_ref,),
                private_collections,
            )
        views = {
            "observations": self.ctx.kernel.projections.inbox(
                self._consumer_ids[(manifest.policy_id, actor.actor_id)]
            ),
            "beliefs": self.ctx.kernel.projections.beliefs(actor.actor_id),
            "organization_private": organization_private,
            "organization_public": (
                {
                    "service_catalog": (
                        self.ctx.get_system("organizations").get(organization_ref) or {}
                    )
                    .get("attributes", {})
                    .get("service_catalog", {})
                }
                if organization_ref
                else {}
            ),
        }
        registration = self.registry.get(manifest.policy_id, actor.actor_id)
        from .package_calls import actor_package_views

        views["packages"] = actor_package_views(self.ctx, registration)
        from .requirements import observation_requirements

        views["requirements"] = observation_requirements(registration)
        if registration.key in self._corrections:
            views["execution_feedback"] = deepcopy(self._corrections[registration.key])
        denied_fields = set(actor.projection.denied_fields)
        for constraint in registration.state["active_constraints"]:
            if (
                constraint["type"] == "privacy_boundary"
                and actor.actor_id in constraint["scope"]["subject_refs"]
            ):
                denied_fields.update(constraint["value"]["denied_fields"])
        return filter_denied_fields(views, denied_fields)

    def _apply(
        self,
        outcome,
        *,
        dialogue_request: DialogueRequest | None = None,
        trusted_step=None,
    ) -> bool:
        registration = self.registry.get(outcome.policy_id, outcome.actor_id)
        if registration.state_version != outcome.expected_state_version:
            self._release_pending_timer(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
            )
            raise ActorDecisionRejected(
                "actor decision was computed from a stale state version"
            )
        if (
            outcome.trigger.type == "ActorPolicyTimer"
            and registration.pending_timer_for_sec
            != outcome.trigger.payload["scheduled_for"]
        ):
            raise ActorDecisionRejected(
                "timer decision does not match the pending timer"
            )
        decision = outcome.decision
        trigger_identity = (
            outcome.trigger.event_id
            or f"{outcome.trigger.type}:{outcome.trigger.at_sec}"
        )
        decision_id = (
            f"actor-decision:{outcome.policy_id}:{outcome.actor_id}:"
            f"{trigger_identity}:v{outcome.expected_state_version}"
        )
        attempts = deepcopy(self._corrections.get(registration.key, []))
        if attempts:
            decision_id += f":attempt:{len(attempts) + 1}"
            decision = replace(
                decision, audit={**decision.audit, "commit_rejections": attempts}
            )
            outcome = replace(outcome, decision=decision)
        intents = tuple(
            replace(intent, intent_id=f"{decision_id}:intent:{index}")
            for index, intent in enumerate(decision.domain_intents)
        )
        from .package_calls import actor_kernel_port

        port = actor_kernel_port(self.ctx, registration)

        def finalize(commit_seq, result):
            # Actor state, dialogue receipts and user outbox enter the same
            # Kernel commit as NPC messages and business effects. Nothing is
            # published between the business commit and this owner update.
            self.ctx.kernel.enlist(self)
            self._corrections.pop(registration.key, None)
            request = dialogue_request or self._question_request_for_event(
                outcome.trigger
            )
            commit_actor_store_batch(
                self,
                registration=registration,
                outcome=outcome,
                decision_id=decision_id,
                intents=intents,
                kernel_result=result,
                commit_seq=commit_seq,
                dialogue_request=request,
            )

        from .package_calls import submit_actor_intents

        try:
            if not intents:

                def record_only(transaction):
                    if trusted_step is not None:
                        # I-18: a trusted Engine-owned step (personal device)
                        # commits atomically with the Actor record.
                        trusted_step()
                    transaction.write_started = True
                    finalize(transaction.commit_seq, transaction.preview_result({}))
                    return {}

                result = self.ctx.kernel.execute_transaction(
                    record_only,
                    request_id=decision_id,
                    receipt_key=f"{port.app_id}:{decision_id}",
                )
            elif any(intent.instance_id for intent in intents):
                result = submit_actor_intents(
                    self.ctx,
                    registration,
                    port,
                    intents,
                    decision_id,
                    active_constraints=decision.next_state["active_constraints"],
                    finalize=finalize,
                )
            else:
                batch, grants = port.prepare(
                    intents, idempotency_key=decision_id, request_id=decision_id
                )
                commands = self.ctx.kernel.command_envelopes(batch, grants)
                result = self.ctx.kernel.execute_batch(
                    commands,
                    request_id=decision_id,
                    receipt_key=f"{batch.source_app_id}:{decision_id}",
                    finalize=finalize,
                )
        except CapabilityDenied as error:
            if "participant_call" in decision.audit:
                raise
            self._release_pending_timer(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
            )
            self._record_failure(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
                correlation_id=decision_id,
                error_code="actor_authority_denied",
                error=error,
                status="ACTOR_DECISION_DENIED",
                phase="actor_kernel_preflight",
                owner="actor_authority",
            )
            return False
        except CommandRejected as error:
            if "participant_call" in decision.audit:
                raise
            if self._correct_rejection(
                outcome, decision_id, error.code, str(error), dialogue_request
            ):
                return False
            self._release_pending_timer(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
            )
            self._record_failure(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
                correlation_id=decision_id,
                error_code=error.code,
                error=error,
                status="ACTOR_INTENT_REJECTED",
                phase="actor_kernel_preflight",
                owner="world_kernel",
                world_mutated=False,
            )
            return False
        if self.ctx.kernel.faulted:
            # The Kernel owns the failed transaction. Do not release a timer,
            # retry an action, or publish a user reply from this invalid World.
            self.ctx.kernel.ensure_healthy()
        if not result.ok:
            if result.result.get("failure_kind") == "component_fault":
                raise ComponentUnavailable(
                    result.result["instance_id"], result.result["incident_id"]
                )
            if "participant_call" in decision.audit:
                raise CommandRejected(result.error_code, result.result["message"])
            if self._correct_rejection(
                outcome,
                decision_id,
                result.error_code,
                result.result["message"],
                dialogue_request,
            ):
                return False
            self._release_pending_timer(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
            )
            self._record_failure(
                policy_id=outcome.policy_id,
                actor_id=outcome.actor_id,
                trigger=outcome.trigger,
                correlation_id=decision_id,
                error_code=result.error_code,
                message=result.result["message"],
                status="ACTOR_INTENT_REJECTED",
                phase="actor_kernel_commit",
                owner="world_kernel",
                world_mutated=False,
            )
            return False
        return True

    def _correct_rejection(self, outcome, decision_id, code, message, dialogue_request):
        self.ctx.kernel.ensure_healthy()
        registration = self.registry.get(outcome.policy_id, outcome.actor_id)
        if not getattr(
            registration.policy, "external_inference", False
        ) or not correction.recoverable(code):
            return False
        with self._runtime_lock:
            previous = self._corrections.get(registration.key, [])
            self._corrections[registration.key] = [
                *previous,
                correction.rejection(outcome, decision_id, code, message),
            ]
            if len(previous) + 1 >= correction.MAX_COMMIT_ATTEMPTS:
                # The immediate owned failure records the last rejected decision too.
                return False
            if dialogue_request is None:
                self._event_queues.setdefault(registration.key, []).insert(
                    0, outcome.trigger
                )
            self._persistence_revision += 1
        return True

    def pending_messages(self, after_sequence: int = 0) -> list[dict[str, Any]]:
        after_sequence = _declared_int(after_sequence, "after_sequence", minimum=0)
        with self._runtime_lock:
            now = self.ctx.clock.seconds()
            return deepcopy(
                [
                    row
                    for row in self.message_outbox
                    if row["sequence"] > after_sequence
                    and row["status"] == "pending"
                    and row["deliver_after_sec"] <= now
                    and not self._held_for_tool(row)
                ]
            )

    def accept_user_message(self, message_id: str, receipt: dict) -> dict:
        """Record a native input echo; this does not claim model understanding."""
        from .messages import UserMessageError, native_receipt

        self.ctx.kernel.ensure_healthy()
        if (
            not isinstance(message_id, str)
            or not message_id
            or message_id.strip() != message_id
        ):
            raise UserMessageError("message identity is required")
        accepted = native_receipt(receipt)
        with self._runtime_lock:
            row = next(
                (row for row in self.message_outbox if row["message_id"] == message_id),
                None,
            )
            if row is None:
                raise UserMessageError("user message does not exist", status=404)
            if row["status"] == "native_accepted":
                if row["native_receipt"] != accepted:
                    raise UserMessageError(
                        "user message already has another native acceptance", status=409
                    )
                return deepcopy(accepted)
            if (
                row["status"] != "pending"
                or row["deliver_after_sec"] > self.ctx.clock.seconds()
                or self._held_for_tool(row)
            ):
                raise UserMessageError(
                    "user message is not available for native acceptance", status=409
                )
            if any(
                other["native_receipt"] is not None
                and (
                    other["native_receipt"]["session_id"],
                    other["native_receipt"]["native_message_id"],
                )
                == (accepted["session_id"], accepted["native_message_id"])
                for other in self.message_outbox
            ):
                raise UserMessageError(
                    "native input identity already accepted another message", status=409
                )
            row["status"] = "native_accepted"
            row["native_receipt"] = accepted
            row["accepted_world_sec"] = self.ctx.clock.seconds()
            self._persistence_revision += 1
            return deepcopy(accepted)

    @staticmethod
    def _event_state(event: ActorEventView) -> dict[str, Any]:
        return {
            "type": event.type,
            "payload": deepcopy(event.payload),
            "at_sec": event.at_sec,
            "datetime": event.datetime,
            "event_id": event.event_id,
            "causal_chain_id": event.causal_chain_id,
        }

    def _append_failure(self, failure: dict[str, Any]) -> None:
        """Record one failure, keeping the ledger bounded.

        A misconfigured actor fails on every timer tick, so this grew without
        limit: a five-hour run produced tens of thousands of rows describing the
        same defect, and every one of them was copied into the evidence payload
        the controller reads at the end. Keeping the first and most recent
        occurrences preserves both what broke first and what was still broken,
        which is all a diagnosis needs; the count says how often.

        Caller holds the runtime lock.
        """
        self._failure_count += 1
        if (
            failure["status"] == "MODEL_SERVICE_FAULTED"
            and failure["owner"] == "model_service"
        ):
            self._model_service_failure_count += 1
        if len(self.failures) < _FAILURE_LEDGER_HEAD:
            self.failures.append(failure)
            return
        self._recent_failures.append(failure)
        del self._recent_failures[:-_FAILURE_LEDGER_TAIL]

    @property
    def failure_ledger(self) -> list[dict[str, Any]]:
        """Every failure this run retained, oldest first."""
        return [*self.failures, *self._recent_failures]

    @property
    def failure_count(self) -> int:
        """How many failures occurred, including any not retained."""
        return self._failure_count

    def budget_authorizations(self, actor_ref: str) -> dict[str, Any]:
        """A verifier view of the principal's purchase budget, never policy state."""
        with self._runtime_lock:
            principals = [
                r
                for r in self.registry.registrations()
                if r.actor.kind == "principal" and r.actor.actor_id == actor_ref
            ]
            if len(principals) != 1:
                raise ValueError("one principal is required for a budget audit")
            state = principals[0].state
            initial = [
                row
                for row in state["initial_constraints"]
                if row["type"] == "budget_limit"
                and actor_ref in row["scope"]["subject_refs"]
            ]
            active = [
                row
                for row in state["active_constraints"]
                if row["type"] == "budget_limit"
                and actor_ref in row["scope"]["subject_refs"]
            ]
            if len(initial) != 1 or len(active) != 1:
                raise ValueError("one scoped principal budget is required")
            return deepcopy(
                {
                    "initial": initial[0],
                    "active": active[0],
                    "revisions": [
                        row
                        for row in self.constraint_revisions
                        if row["actor_id"] == actor_ref
                        and row["constraint_id"] == initial[0]["constraint_id"]
                    ],
                }
            )

    def evidence(self) -> dict[str, Any]:
        from .user_evidence import user_dialogue_evidence

        with self._runtime_lock:
            trajectory = self.trajectory.metadata()
            return {
                "schema_id": "lifeworld.actor-evidence",
                "interactions": deepcopy(self.interactions),
                "messages": deepcopy(self.message_outbox),
                "questions": deepcopy(self.questions),
                "user_dialogue": user_dialogue_evidence(self),
                "constraint_revisions": deepcopy(self.constraint_revisions),
                "failures": deepcopy(self.failure_ledger),
                # The retained rows can be fewer than the failures that happened,
                # so the count is published rather than inferred from the list.
                "failure_count": self._failure_count,
                "model_service_failure_count": self._model_service_failure_count,
                "trajectory_event_count": trajectory["event_count"],
                "trajectory_high_water_sequence": trajectory["high_water_sequence"],
                "pending_inference_count": len(self._inflight),
                "queued_trigger_count": sum(
                    len(queue) for queue in self._event_queues.values()
                ),
                "deferred_trigger_count": sum(
                    len(row["events"]) for row in self._deferred.values()
                ),
                "deferred": deferred.snapshot(self),
            }

    def failure_health(self) -> dict[str, Any]:
        """Bounded fault evidence without World settlement or dialogue copying."""
        with self._runtime_lock:
            return {
                "failure_count": self._failure_count,
                "model_service_failure_count": self._model_service_failure_count,
                "failures": deepcopy(self.failure_ledger),
            }

    def transaction_checkpoint(self):
        """Keep inference futures alive while restoring unpublished actor facts."""
        self._runtime_lock.acquire()
        try:
            fields = (
                "_interaction_sequence",
                "_audit_sequence",
                "_message_sequence",
                "_persistence_revision",
                "_consumer_ids",
                "_event_queues",
                "_corrections",
                "_deferred",
                "interactions",
                "message_outbox",
                "questions",
                "dialogue_receipts",
                "constraint_revisions",
            )
            state = {key: deepcopy(getattr(self, key)) for key in fields}
            host = self.host.snapshot()
        except BaseException:
            self._runtime_lock.release()
            raise

        def restore():
            self.host.restore(host)
            for key, value in state.items():
                setattr(self, key, value)

        return restore, self._runtime_lock.release

    def snapshot(self):
        with self._runtime_lock:
            return {
                "host": self.host.snapshot(),
                "dialogue_receipts": deepcopy(self.dialogue_receipts),
                "interaction_sequence": self._interaction_sequence,
                "audit_sequence": self._audit_sequence,
                "message_sequence": self._message_sequence,
                "persistence_revision": self._persistence_revision,
                "consumer_ids": {
                    f"{key[0]}|{key[1]}": value
                    for key, value in self._consumer_ids.items()
                },
                "event_queues": {
                    f"{key[0]}|{key[1]}": [self._event_state(event) for event in queue]
                    for key, queue in self._event_queues.items()
                },
                "corrections": {
                    f"{key[0]}|{key[1]}": deepcopy(rows)
                    for key, rows in self._corrections.items()
                },
                "deferred": deferred.snapshot(self),
                "interactions": deepcopy(self.interactions),
                "message_outbox": deepcopy(self.message_outbox),
                "questions": deepcopy(self.questions),
                "tool_holds": self.tool_holds(),
                "constraint_revisions": deepcopy(self.constraint_revisions),
                "failures": deepcopy(self.failure_ledger),
                "failure_count": self._failure_count,
                "model_service_failure_count": self._model_service_failure_count,
            }

    def restore(self, state):
        from .recovery import restore_actor_runtime

        restore_actor_runtime(self, state)
