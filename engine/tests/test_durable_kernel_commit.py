from __future__ import annotations

from copy import deepcopy
import json

import pytest

from lifeworld.core.base_system import BaseSystem
from lifeworld.core.commit_envelope import (
    KernelCommitCandidate,
    KernelCommitContractError,
)
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.core.event_contracts import (
    CAUSAL_ROLE_DERIVED_ONLY,
    AudienceContract,
)
from lifeworld.core.events import CATEGORY_SYSTEM, Event
from lifeworld.core.world import World
from lifeworld.kernel.commands import CommandEnvelope, CommandPlan, EffectRequest
from lifeworld.kernel.incidents import WorldFaultedError


class DurableOwner(BaseSystem):
    name = "durable_owner"

    def __init__(self, ctx, *, fail_on_event: bool = False):
        super().__init__(ctx)
        self.value = 0
        self.fail_on_event = fail_on_event

    def register(self) -> None:
        self.ctx.bus.contracts.register_internal(
            "DurableValueChanged",
            required=("area", "value"),
            properties={
                "area": ("string",),
                "value": ("integer",),
            },
            categories=(CATEGORY_SYSTEM,),
            producer_systems=(self.name,),
            consumer_systems=(self.name,),
            causal_role=CAUSAL_ROLE_DERIVED_ONLY,
            projectable=True,
            allow_extra=False,
            audience=AudienceContract(
                classification="public",
                public=True,
                area_fields=("area",),
            ),
        )
        self.ctx.bus.subscribe(
            "DurableValueChanged",
            self._on_value_changed,
            subscriber_name=self.name,
        )
        self.ctx.kernel.registry.register_command(
            "durable_owner.set",
            self._plan_set,
            producer_system=self.name,
        )

    def _plan_set(self, command: CommandEnvelope) -> CommandPlan:
        value = int(command.payload["value"])
        return CommandPlan(
            {"value": value},
            events=(
                Event(
                    "DurableValueChanged",
                    {"area": "central", "value": value},
                    source="system:durable_owner",
                ),
            ),
            changed_refs=("durable-owner:primary",),
            effects=(
                EffectRequest(
                    kind="notification",
                    payload={"value": value},
                    destination="current-idempotent-adapter",
                    dedupe_key="durable-owner:value:7",
                    effect_id="effect-durable-value-7",
                ),
            ),
        )

    def _on_value_changed(self, event: Event) -> None:
        self.value = int(event.payload["value"])
        if self.fail_on_event:
            raise RuntimeError("injected World owner install failure")

    def snapshot(self) -> dict:
        return {"value": self.value}

    def restore(self, state: dict) -> None:
        if type(state) is not dict or set(state) != {"value"}:
            raise ValueError("invalid durable owner snapshot")
        self.value = int(state["value"])


def _world(*, fail_owner: bool = False) -> tuple[World, DurableOwner]:
    world = World(seed=7505)
    owner = world.register_system(DurableOwner(world.ctx, fail_on_event=fail_owner))
    world.kernel.projections.install_actor_route(
        "durable-notices",
        "user",
        ("DurableValueChanged",),
        source_id="durable-owner-notices",
        area_refs=("central",),
    )
    return world, owner


def _command() -> CommandEnvelope:
    return CommandEnvelope(
        "durable_owner.set",
        {"value": 7},
        aggregate_ref="durable-owner:primary",
        command_id="durable-command-7",
    )


def _json_value(value):
    return json.loads(
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def _participant_state(world: World, owner: DurableOwner) -> dict:
    kernel = world.kernel.snapshot()
    return _json_value(
        {
            "owner": owner.snapshot(),
            "event_store": kernel["event_store"],
            "unit_of_work": kernel["unit_of_work"],
            "receipts": kernel["receipts"],
            "outbox": kernel["outbox"],
            "projections": kernel["projections"],
            "world_sec": world.clock.seconds(),
        }
    )


def _fsynced_fixture(tmp_path):
    producer, owner = _world()
    baseline = deepcopy(producer.snapshot())
    root = tmp_path / "world-durability"
    store = WorldStateStore.create(root, baseline)
    result = producer.kernel.execute_batch(
        (_command(),),
        request_id="durable-transaction-7",
        receipt_key="test-app:idem-7",
    )
    assert result.ok
    store.save(producer)
    record = store.journal.recovery().tail[-1]
    expected = _participant_state(producer, owner)
    store.close()
    return root, record, result, expected


def _inject_install_failure(world: World, owner: DurableOwner, point: str, monkeypatch):
    def crash(*_args, **_kwargs):
        raise RuntimeError(f"injected {point} install failure")

    if point == "world_owner":
        monkeypatch.setattr(owner, "restore", crash)
    elif point == "event_store":
        monkeypatch.setattr(world.kernel.event_store, "restore", crash)
    elif point == "unit_of_work":
        monkeypatch.setattr(world.kernel.unit_of_work, "restore", crash)
    elif point == "receipt":
        monkeypatch.setattr(world.kernel, "_validated_receipt", crash)
    elif point == "outbox":
        monkeypatch.setattr(world.kernel.outbox, "restore", crash)
    elif point == "projection":
        monkeypatch.setattr(world.kernel.projections, "restore", crash)
    else:
        raise AssertionError(f"unknown fault point: {point}")


def test_prepare_candidate_is_pure_detached_and_strict():
    world, owner = _world()
    before = _participant_state(world, owner)
    store = world.kernel.event_store
    commit_seq = store.begin("pure-transaction")
    store.record(
        Event(
            "PureDiagnostic",
            {},
            source="system:test",
            commit_id="pure-transaction",
            commit_seq=commit_seq,
        )
    )
    candidate = store.prepare_commit(
        schedules=[],
        effects=[],
        revision_updates={},
        receipt=None,
        world_sec=0,
    )

    assert _participant_state(world, owner) == before
    detached = candidate.as_dict()
    detached["events"].clear()
    assert len(candidate.as_dict()["events"]) == 1
    store.abandon()

    valid = candidate.as_dict()
    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(dict(valid, unexpected=True))
    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(dict(valid, commit_id=" bad "))
    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(dict(valid, world_sec=True))

    class DictSubclass(dict):
        pass

    class ListSubclass(list):
        pass

    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(DictSubclass(valid))
    subclass_rows = deepcopy(valid)
    subclass_rows["events"] = ListSubclass(valid["events"])
    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(subclass_rows)
    subclass_revisions = deepcopy(valid)
    subclass_revisions["revision_updates"] = DictSubclass()
    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(subclass_revisions)
    subclass_receipt = deepcopy(valid)
    subclass_receipt["receipt"] = DictSubclass(
        key="test:receipt",
        value={},
    )
    with pytest.raises(KernelCommitContractError):
        KernelCommitCandidate.from_mapping(subclass_receipt)


@pytest.mark.parametrize(
    "failure_point",
    [
        "world_owner",
        "event_store",
        "unit_of_work",
        "receipt",
        "outbox",
        "projection",
    ],
)
def test_fsynced_record_reopens_after_every_participant_install_failure(
    tmp_path,
    monkeypatch,
    failure_point,
):
    root, record, expected_result, expected = _fsynced_fixture(tmp_path)

    failed_store, failed_snapshot = WorldStateStore.open(root)
    failed_world, failed_owner = _world(fail_owner=failure_point == "world_owner")
    external_calls: list[str] = []
    failed_world.kernel.outbox.register_handler(
        "current-idempotent-adapter",
        lambda message: external_calls.append(message.effect_id),
    )
    _inject_install_failure(
        failed_world,
        failed_owner,
        failure_point,
        monkeypatch,
    )
    with pytest.raises(WorldFaultedError):
        failed_world.restore(failed_snapshot)
    assert failed_world.kernel.status == "FAULTED"
    assert external_calls == []
    assert [row.transaction_id for row in failed_store.journal.recovery().tail] == [
        record.transaction_id
    ]
    failed_store.close()
    monkeypatch.undo()

    reopened, recovered_snapshot = WorldStateStore.open(root)
    recovered, recovered_owner = _world()
    recovered_external_calls: list[str] = []
    recovered.kernel.outbox.register_handler(
        "current-idempotent-adapter",
        lambda message: recovered_external_calls.append(message.effect_id),
    )

    def forbid_new_publish(*_args, **_kwargs):
        raise AssertionError("recovery must dispatch existing events, never publish")

    monkeypatch.setattr(recovered.bus, "publish", forbid_new_publish)
    recovered.restore(recovered_snapshot)

    assert _participant_state(recovered, recovered_owner) == expected
    assert [row.transaction_id for row in reopened.journal.recovery().tail] == [
        record.transaction_id
    ]
    assert (
        recovered.kernel.event_store.commits()[0]["commit_id"]
        == "durable-transaction-7"
    )
    assert list(recovered.kernel.snapshot()["receipts"]) == ["test-app:idem-7"]
    assert recovered_external_calls == []
    assert [row["event_id"] for row in recovered.kernel.event_store.events()] == [
        "evt_0"
    ]

    monkeypatch.undo()
    before_retry = _participant_state(recovered, recovered_owner)
    retried = recovered.kernel.execute_batch(
        (_command(),),
        request_id="durable-transaction-7",
        receipt_key="test-app:idem-7",
    )
    assert retried == expected_result
    assert _participant_state(recovered, recovered_owner) == before_retry
    reopened.close()
