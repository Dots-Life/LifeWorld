from copy import deepcopy
import hashlib
import json

import pytest

from lifeworld.core.causality import CausalContractError, RealizedCausalLedger
from lifeworld.core.events import CATEGORY_SYSTEM, Event, SystemEvents
from lifeworld.kernel.event_store import EventStore
from tests.test_causal_schedule import (
    _compiled,
    _commit_authored,
    _derivation,
    _derived_payload,
    _derived_sources,
)


def install(store, identifier):
    store.begin(identifier)
    candidate = store.prepare_commit(
        schedules=[], effects=[], revision_updates={}, receipt=None
    )
    return store.install(candidate)


def test_commit_index_rebuild_rejects_duplicates_without_advancing_cursor():
    store = EventStore()
    for i in range(200):
        install(store, f"commit-{i}")
    restored = EventStore()
    restored.restore(store.snapshot())
    before = restored.snapshot()
    with pytest.raises(RuntimeError, match="globally unique"):
        install(restored, "commit-4")
    restored.abandon()
    assert restored.snapshot() == before
    install(restored, "commit-200")
    assert [r["commit_seq"] for r in restored.tail(197)] == [198, 199, 200]
    assert restored.tail(201) == ()
    assert len(restored.tail(-10)) == 201
    exported = restored.snapshot()
    exported["commits"][0]["commit_id"] = "changed"
    assert restored.commits()[0]["commit_id"] == "commit-0"
    # Standalone records obey the same uniqueness contract, including after load.
    event = Event(
        "JournalTick",
        {},
        source="system:journal_test",
        event_id="outside",
        commit_id="commit-4",
    )
    with pytest.raises(RuntimeError, match="globally unique"):
        restored.record(event)
    assert restored.position == 200


def test_causal_forks_match_full_digest_and_rebuild_with_long_history():
    registry, schedule = _compiled()
    bus, ledger, authored = _commit_authored(registry, schedule)
    events = list(authored)
    parent = schedule.events[0].node.envelope.causal_node_ref
    for tick in range(400):
        working = ledger.clone()
        candidate = ledger.clone()
        derivation = _derivation(
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED, tick=tick
        )
        envelope = working.derive_child(
            (parent,), source_ref="source:regional-impact-model", derivation=derivation
        )
        event = bus.publish(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                _derived_payload(envelope, derivation),
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        )
        working.append_committed(event)
        candidate.append_committed(deepcopy(event))
        assert working.digest() == candidate.digest()
        ledger.accept(candidate)
        with pytest.raises(CausalContractError, match="stale"):
            working.digest()
        events.append(event)
        parent = envelope.causal_node_ref
    expected = hashlib.sha256(
        json.dumps(
            [r.as_dict() for r in ledger.records()],
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    assert ledger.digest() == expected
    rebuilt = RealizedCausalLedger.rebuild(registry, _derived_sources(), events)
    assert rebuilt.digest() == expected
    with pytest.raises(CausalContractError, match="duplicate committed event_id"):
        ledger.clone().append_committed(events[-1])
    with pytest.raises(CausalContractError, match="has not been realized"):
        ledger.clone().derive_child(
            ("causal-node:missing",),
            source_ref="source:regional-impact-model",
            derivation=derivation,
        )
