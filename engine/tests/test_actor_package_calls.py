"""Typed package actions share Actor authority, real identity and one commit."""

from copy import deepcopy

from lifeworld.actors import (
    Actor,
    ActorAuthority,
    ActorDecision,
    ActorHumanMessage,
    ActorPolicyManifest,
    ActorRuntime,
)
from lifeworld.actors.package_calls import submit_actor_intents
from lifeworld.apps.kernel_protocol import KernelIntent, KernelPort
from lifeworld.authoring.schema import object_schema
from lifeworld.core.world import World
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin
from tests.test_actor_protocol import _authority_dict, _permissions

ACTOR = "service:reviewer"
POLICY = "review-policy"
APP = "communications"
INSTANCE = "review-office"


class ReviewPolicy:
    manifest = ActorPolicyManifest(POLICY, APP, ("service_worker",), ())

    def __init__(self, recipient):
        self.recipient = recipient

    def intents(self):
        return (
            KernelIntent(
                "review.record",
                {"record_id": "review-1"},
                "plugin:" + INSTANCE,
                instance_id=INSTANCE,
            ),
            KernelIntent(
                "communication.message.send",
                {
                    "recipient_ref": self.recipient,
                    "body": "审核记录已提交",
                    "subject": "进度",
                },
                "thread:care",
            ),
        )

    def decide(self, observation):
        intents = self.intents()
        state = {
            **deepcopy(observation.state),
            "decisions": observation.state["decisions"] + 1,
        }
        return ActorDecision(
            next_state=state,
            selected_outcome="send_message",
            claimed_effect=observation.actor.authority.claimed_effect_for(
                "send_message", intents
            ),
            domain_intents=intents,
            human_message=ActorHumanMessage("审核记录已提交", "进度"),
            wake_at_sec=None,
        )


def build(recipient="resident", grant=True):
    world = World(seed=43)
    world.register_system(CommunicationSystem(world.ctx))
    plugin = Plugin().record(
        "reviews", object_schema(dict(actor_id={"type": "string"}), ("actor_id",))
    )

    @plugin.command(
        "review.record",
        input_schema=object_schema(dict(record_id={"type": "string"}), ("record_id",)),
        output_schema=object_schema(dict(status={"type": "string"}), ("status",)),
    )
    def record(ctx, request):
        with ctx.transaction() as tx:
            tx.records.insert(
                "reviews", request.payload["record_id"], {"actor_id": request.actor_id}
            )
            return tx.finish({"status": "recorded"})

    package = install_plugin(
        world,
        plugin,
        package_id=INSTANCE,
        binding={
            "resources": {},
            "actor_grants": [
                dict(
                    actor_id=ACTOR,
                    policy_id=POLICY,
                    commands=["review.record"],
                    views=[],
                )
            ]
            if grant
            else [],
        },
    )
    authority = _authority_dict(ACTOR, communication=True)
    authority["capabilities"].append(
        dict(capability="review.record", resource_scope=["plugin:" + INSTANCE])
    )
    authority["fulfillment_policy"]["reachable_outcomes"][0]["domain_intents"].insert(
        0, "review.record"
    )
    actor = Actor(
        ACTOR,
        "service_worker",
        "审核员",
        ActorAuthority.from_dict(authority, actor_id=ACTOR),
    )
    policy = ReviewPolicy(recipient)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    constraints = []
    runtime.register_policy(
        package_app_id=APP,
        actor=actor,
        policy=policy,
        permissions=_permissions(APP, actor.authority),
        initial_state={"active_constraints": constraints, "decisions": 0},
        initial_wake_at_sec=100,
    )
    return world, package, runtime, runtime.registry.registrations()[0]


def test_actor_package_action_and_message_use_real_actor_and_replayed_receipt_once():
    world, package, runtime, registration = build()
    world.ctx.current_user = "stranger"
    world.settle_until(100)
    assert registration.state["decisions"] == 1, runtime.failures
    row = package.state["records"]["reviews"]["review-1"]["data"]
    assert row["actor_id"] == ACTOR
    assert len(world.get_system("communication").messages) == 1
    restored, other, other_runtime, other_registration = build()
    restored.restore(world.snapshot())
    assert other_runtime.snapshot() == runtime.snapshot()
    assert other.state == package.state
    decision_id = runtime.interactions[0]["decision_id"]
    for current, current_registration in (
        (world, registration),
        (restored, other_registration),
    ):
        before = current.kernel.event_store.position
        port = KernelPort(current.kernel, current_registration.permissions, ACTOR)
        result = submit_actor_intents(
            current.ctx,
            current_registration,
            port,
            registration.policy.intents(),
            decision_id,
        )
        assert result.ok
        assert current.kernel.event_store.position == before
        assert len(current.get_system("communication").messages) == 1


def test_invalid_canonical_input_rejects_package_record_and_actor_decision_atomically():
    world, package, runtime, registration = build(recipient="")
    world.settle_until(100)
    assert package.state["records"] == {}
    assert world.get_system("communication").messages == {}
    assert registration.state["decisions"] == 0
    assert runtime.failures[-1]["error_code"] == "invalid_length"
    assert world.kernel.status == "RUNNING"


def test_actor_own_permission_does_not_replace_package_publisher_grant():
    world, package, runtime, registration = build(grant=False)
    world.settle_until(100)
    assert package.state["records"] == {}
    assert registration.state["decisions"] == 0
    assert runtime.failures[-1]["status"] == "ACTOR_DECISION_DENIED"
    assert world.kernel.status == "RUNNING"


def observation_world(*, publisher_grant=True):
    from tests.test_plugin_observation_views import school
    from lifeworld.actors.protocol import ActorProjectionScope

    world, package, port, loads = school(
        observation={"refresh_delay_sec": 10},
        binding={
            "actor_grants": [
                dict(
                    actor_id="alice",
                    policy_id=POLICY,
                    commands=[],
                    views=["school.result"],
                )
            ]
            if publisher_grant
            else []
        },
    )
    authority = _authority_dict("alice", communication=True)
    authority["capabilities"].append(
        dict(capability="school.result", resource_scope=["plugin:school"])
    )
    actor = Actor(
        "alice",
        "service_worker",
        "审核员",
        ActorAuthority.from_dict(authority, actor_id="alice"),
        attributes={
            "package_observations": [
                dict(
                    id="result", instance_id="school", view="school.result", payload={}
                )
            ]
        },
        projection=ActorProjectionScope(denied_fields=("details",)),
    )
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    return world, package, runtime, actor, port, loads


def test_actor_observations_keep_identity_delay_privacy_and_restore_pending_projection():
    world, package, runtime, actor, app, loads = observation_world()
    runtime.register_policy(
        package_app_id=APP,
        actor=actor,
        policy=ReviewPolicy("resident"),
        permissions=_permissions(APP, actor.authority),
        initial_state={"active_constraints": []},
    )
    registration = runtime.registry.registrations()[0]
    world.ctx.current_user = "bob"

    def view():
        return runtime._views(registration.policy.manifest, actor, None)["packages"][
            "result"
        ]

    assert view()["status"] == "updating"
    for _ in range(3):
        assert view()["status"] == "updating"
    assert loads == ["alice"]
    assert app.query("school", "school.result", {})["status"] == "updating"
    baseline = deepcopy(world.snapshot())
    other, _, other_runtime, other_actor, _, _ = observation_world()
    other_runtime.register_policy(
        package_app_id=APP,
        actor=other_actor,
        policy=ReviewPolicy("resident"),
        permissions=_permissions(APP, other_actor.authority),
        initial_state={"active_constraints": []},
    )
    other.restore(baseline)
    for current, current_runtime, current_actor in (
        (world, runtime, actor),
        (other, other_runtime, other_actor),
    ):
        current.clock.skip_to(10)
        value = current_runtime._views(
            registration.policy.manifest, current_actor, None
        )
        assert value["packages"]["result"] == {"score": 42}


def test_actor_cannot_register_an_ungranted_package_view_or_private_query():
    import pytest
    from worldengine_sdk import PluginError

    world, _, runtime, actor, _, _ = observation_world(publisher_grant=False)
    with pytest.raises(PluginError, match="school.result"):
        runtime.register_policy(
            package_app_id=APP,
            actor=actor,
            policy=ReviewPolicy("resident"),
            permissions=_permissions(APP, actor.authority),
            initial_state={"active_constraints": []},
        )
    assert not runtime.registry.registrations()
    with pytest.raises(PluginError) as error:
        from tests.test_plugin_observation_views import school

        school(
            binding={
                "actor_grants": [
                    dict(
                        actor_id="alice",
                        policy_id=POLICY,
                        commands=[],
                        views=["school.internal"],
                    )
                ]
            }
        )
    assert error.value.code == "actor_view_not_exported"


def test_model_package_action_is_bound_to_installed_schema_and_cannot_redirect_target():
    import pytest
    from lifeworld.actors.business_actions import (
        validate_business_actions,
        action_intents,
    )
    from lifeworld.actors.package_calls import validate_actor_packages
    from lifeworld.authoring.schema import AuthoringError

    world, package, runtime, registration = build()
    action = dict(
        id="review",
        description="登记审核记录",
        capability="review.record",
        instance_id=INSTANCE,
        resource_ref="plugin:" + INSTANCE,
        input_schema=object_schema({"record_id": {"type": "string"}}, ["record_id"]),
        payload={"record_id": {"$ref": "input.record_id"}},
    )
    actions = validate_business_actions([action])
    validate_actor_packages(
        world.ctx,
        registration.actor,
        registration.policy.manifest,
        registration.permissions,
        {"scenario": {"business_actions": actions}},
    )
    intents = action_intents(
        [dict(id="review", arguments={"record_id": "model-1"})],
        actions=actions,
        actor=registration.actor,
        outcome="send_message",
    )
    assert intents[0].instance_id == INSTANCE
    result = submit_actor_intents(
        world.ctx,
        registration,
        KernelPort(world.kernel, registration.permissions, ACTOR),
        intents,
        "model-decision",
    )
    assert result.ok
    assert package.state["records"]["reviews"]["model-1"]["data"]["actor_id"] == ACTOR
    with pytest.raises(AuthoringError):
        validate_business_actions([{**action, "resource_ref": "plugin:other"}])
    bad = {**action, "payload": {"record_id": 12}}
    with pytest.raises(AuthoringError):
        validate_actor_packages(
            world.ctx,
            registration.actor,
            registration.policy.manifest,
            registration.permissions,
            {"scenario": {"business_actions": [bad]}},
        )
