"""Institutional decisions can satisfy shared obligations without engine edits."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy

import pytest

from lifeworld.authoring.contracts import capability
from lifeworld.domain.commitments import CommitmentSystem
from lifeworld.kernel import CommandEnvelope, CommandRejected
from lifeworld.plugins.runtime import install_plugin, install_plugins
from tests.test_python_plugin_runtime import capacity_world
from worldengine_sdk import Plugin, PluginError


FIELDS = dict(
    subject={"type": "string"},
    status={"type": "string"},
    result={"type": "string"},
    expires={"type": "integer"},
    private_notes={"type": "string"},
)
SCHEMA = dict(
    type="object", properties=FIELDS, required=list(FIELDS), additionalProperties=False
)


def package():
    plugin = (
        Plugin()
        .record("decisions", SCHEMA)
        .evidence(
            "decisions",
            subject_field="subject",
            claims=["result"],
            valid_when={"status": "published"},
            valid_until_field="expires",
        )
    )

    @plugin.command("office.decide")
    def decide(ctx, request):
        with ctx.transaction() as tx:
            tx.records.upsert("decisions", "decision", request.payload["data"])
            if request.payload.get("reserve"):
                tx.command(
                    "capacity.reserve",
                    dict(resource_id="room", reservation_id="exam-seat", quantity=3),
                )
            return tx.finish(ctx.records.evidence("decisions", "decision"))

    @plugin.command("office.delete")
    def delete(ctx, request):
        with ctx.transaction() as tx:
            tx.records.delete("decisions", "decision")
            return tx.finish()

    return plugin


def build():
    world = capacity_world()
    world.register_system(CommitmentSystem(world.ctx))
    runtime = install_plugin(
        world,
        package(),
        package_id="office",
        instance_id="school",
        binding={"actor_id": "school", "resources": {"capacity.reserve": ["room"]}},
    )
    return world, runtime


def data(**overrides):
    return (
        dict(
            subject="resident",
            status="prepared",
            result="passed",
            expires=100,
            private_notes="not exported",
            **overrides,
        )
        if not overrides
        else {**data(), **overrides}
    )


def requirement(runtime, **overrides):
    return (
        dict(
            key="decision",
            kind=runtime.record_evidence["decisions"].kind,
            subject_ref="resident",
            issuer_ref="school",
            claims={"result": "passed"},
            current_version=True,
            **overrides,
        )
        if not overrides
        else {**requirement(runtime), **overrides}
    )


def verify(world, runtime, version, **overrides):
    return world.kernel.registry.evidence.verify(
        [requirement(runtime, **overrides)],
        [dict(key="decision", ref="decision", version=version)],
        at_sec=world.clock.seconds(),
    )


def act(world, name, actor, payload):
    capability(name).validate_input(payload)
    return world.kernel.execute_batch(
        (CommandEnvelope(name, payload, actor_ref=actor, source="app:office"),)
    )


def test_publication_correction_revocation_and_expiry_preserve_verified_history():
    world, runtime = build()
    runtime.command("office.decide", actor_id="school", payload={"data": data()})
    with pytest.raises(CommandRejected):
        verify(world, runtime, 1)
    runtime.command(
        "office.decide", actor_id="school", payload={"data": data(status="published")}
    )
    before = deepcopy(world.snapshot())
    receipt = verify(world, runtime, 2)[0]
    assert receipt["claims"] == {"result": "passed"}
    assert world.snapshot() == before
    with pytest.raises(CommandRejected):
        verify(world, runtime, 2, issuer_ref="other-school")
    with pytest.raises(CommandRejected):
        verify(world, runtime, 2, claims={"private_notes": "not exported"})
    runtime.command(
        "office.decide",
        actor_id="school",
        payload={"data": data(status="published", result="failed")},
    )
    with pytest.raises(CommandRejected):
        verify(world, runtime, 2)
    assert verify(world, runtime, 2, current_version=False)[0]["claims"] == {
        "result": "passed"
    }
    runtime.command(
        "office.decide", actor_id="school", payload={"data": data(status="revoked")}
    )
    with pytest.raises(CommandRejected):
        verify(world, runtime, 2, current_version=False)
    assert receipt["claims"] == {"result": "passed"}
    runtime.command(
        "office.decide", actor_id="school", payload={"data": data(status="published")}
    )
    world.settle_until(100)
    with pytest.raises(CommandRejected):
        verify(world, runtime, 5)


def test_late_shared_reservation_failure_cannot_publish_attestation():
    world, runtime = build()
    before = tuple(world.kernel.event_store.events())
    with pytest.raises(PluginError) as error:
        runtime.command(
            "office.decide", actor_id="school",
            payload={"data": data(status="published"), "reserve": True},
        )
    assert error.value.code == "capacity_unavailable"
    assert tuple(world.kernel.event_store.events()) == before
    assert runtime.state["records"] == {}
    assert world.kernel.status == "RUNNING"


@pytest.mark.parametrize("operation", ["delete", "reuse_identity"])
def test_attestation_identity_change_cannot_commit(operation):
    world, runtime = build()
    runtime.command("office.decide", actor_id="school", payload={"data": data(status="published")})
    before = world.snapshot()
    command, payload = (
        ("office.delete", {}) if operation == "delete"
        else ("office.decide", {"data": data(subject="other")})
    )
    with pytest.raises(PluginError) as error:
        runtime.command(command, payload, actor_id="school")
    assert error.value.code == "invalid_record_evidence"
    assert world.snapshot() == before
    assert world.kernel.status == "RUNNING"


def test_another_institution_cannot_supply_proof_and_shared_obligation_replays():
    world, runtime = build()
    other = install_plugin(
        world,
        package(),
        package_id="office",
        instance_id="builder",
        binding={"actor_id": "builder"},
    )
    other.command(
        "office.decide", actor_id="builder", payload={"data": data(status="published")}
    )
    with pytest.raises(CommandRejected):
        verify(world, runtime, 1)
    obligation = dict(
        obligation_id="admission",
        kind="qualification",
        obligor_ref="resident",
        obligee_ref="employer",
        due_sec=80,
        description="Current qualification",
        preconditions=[],
        evidence_requirements=[requirement(runtime)],
        resource_claim={},
        breach_policy={},
        remedies=[],
    )
    assert act(
        world,
        "commitment.create",
        "resident",
        dict(
            commitment_id="job",
            kind="admission",
            title="Job qualification",
            participants=["resident", "employer"],
            obligations=[obligation],
            evidence=[],
            linked_refs=[],
            activate=False,
        ),
    ).ok
    assert act(world, "commitment.accept", "employer", dict(commitment_id="job")).ok
    assert act(world, "commitment.activate", "resident", dict(commitment_id="job")).ok
    before, position = deepcopy(world.snapshot()), world.kernel.event_store.position
    runtime.command(
        "office.decide", actor_id="school", payload={"data": data(status="published")}
    )
    assert act(
        world,
        "commitment.obligation.satisfy",
        "employer",
        dict(
            commitment_id="job",
            obligation_id="admission",
            evidence=[dict(key="decision", ref="decision", version=1)],
        ),
    ).ok
    restored, restored_runtime = build()
    install_plugin(
        restored,
        package(),
        package_id="office",
        instance_id="builder",
        binding={"actor_id": "builder"},
    )
    replay_domain_tail(restored, before, world.kernel.event_store.tail(position))
    assert restored.snapshot()["systems"] == world.snapshot()["systems"]
    assert verify(restored, restored_runtime, 1) == verify(world, runtime, 1)


def test_invalid_evidence_preflight_installs_none_of_the_group():
    world = capacity_world()
    bad = (
        Plugin()
        .record("decisions", SCHEMA)
        .evidence(
            "decisions",
            subject_field="missing",
            claims=["result"],
            valid_when={"status": "published"},
        )
    )
    before = deepcopy(world.snapshot())
    with pytest.raises(PluginError, match="subject_field"):
        install_plugins(
            world,
            [
                dict(plugin=package(), package_id="office", instance_id="school"),
                dict(plugin=bad, package_id="bad"),
            ],
        )
    assert world.snapshot() == before
    assert not any(
        name.startswith("package:") for name in world.kernel.registry.evidence.providers
    )


@pytest.mark.parametrize("corrupt", ["missing", "current", "subject"])
def test_attestation_snapshot_rejects_broken_or_reassigned_history(corrupt):
    world, runtime = build()
    runtime.command(
        "office.decide", {"data": data(status="published")}, actor_id="school"
    )
    runtime.command(
        "office.decide",
        {"data": data(status="published", result="corrected")},
        actor_id="school",
    )
    snapshot = runtime.snapshot()
    row = snapshot["state"]["records"]["decisions"]["decision"]
    if corrupt == "missing":
        del row["evidence_versions"]["1"]
    elif corrupt == "current":
        row["evidence_versions"]["2"]["result"] = "tampered"
    else:
        row["evidence_versions"]["1"]["subject"] = "someone-else"
    before = deepcopy(runtime.snapshot())
    with pytest.raises(PluginError):
        runtime.restore(snapshot)
    assert runtime.snapshot() == before
