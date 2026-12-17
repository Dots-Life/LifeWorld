from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.apps.package_schema import list_installed_packages
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.server.service import ToolError, WorldMCPService
from lifeworld.worldgen import Persona


ROOT = Path(__file__).resolve().parents[1]


def test_every_current_builtin_has_an_explicit_product_interaction_contract():
    packages = list_installed_packages()
    receipt_operations = set()

    for app_id, package in packages.items():
        # Content releases vary; the loader validates the current protocol.
        assert package.app_kernel_protocol_id == "lifeworld.app-kernel"
        assert package.interaction.screens
        assert package.interaction.operations
        for operation in package.interaction.operations:
            assert operation.view_model
            assert operation.input_adapter is not None
            assert operation.error_mapping
            assert operation.loading_policy in {"none", "inline", "button", "page"}
            if operation.interaction_kind == "query":
                assert operation.idempotency_policy == "query"
                assert operation.success_transition != "receipt"
            if operation.success_transition == "receipt":
                receipt_operations.add((app_id, operation.name))

    assert receipt_operations >= {
        ("bank", "pay"),
        ("bank", "request_refund"),
        ("medical", "pay_bill"),
    }


def test_uploaded_document_bytes_are_owner_and_app_scoped(tmp_path):
    store = ScopedDocumentStore(tmp_path / "documents")
    content = b"%PDF-1.7\nreal uploaded bytes"
    record = store.put(
        owner_id="lin_yao",
        app_id="docs",
        display_name="出院结算单.pdf",
        mime="application/pdf",
        content=content,
        world_time="2026-09-01T08:30:00",
    )

    assert (
        store.read(record["document_id"], owner_id="lin_yao", app_id="docs") == content
    )
    with pytest.raises(PermissionError):
        store.read(record["document_id"], owner_id="lin_yao", app_id="visa")
    with pytest.raises(PermissionError):
        store.read(record["document_id"], owner_id="other", app_id="docs")

    reopened = ScopedDocumentStore(tmp_path / "documents")
    reopened.restore(store.snapshot())
    assert (
        reopened.read(record["document_id"], owner_id="lin_yao", app_id="docs")
        == content
    )


def test_virtual_sleep_waits_for_actor_inference_outside_lifecycle_lock():
    inference_started = Event()
    release_inference = Event()

    class Clock:
        value = 0

        def seconds(self):
            return self.value

        def start(self):
            """The coordinator starts the clock on first contact; a stand-in
            has to accept that call even when it has no wall flow to begin."""

    class ActorRuntime:
        pending = False

        def has_pending_inference(self):
            return self.pending

        def wait_for_pending_inference(self):
            inference_started.set()
            assert release_inference.wait(timeout=5)
            self.pending = False
            return True

    class World:
        def __init__(self):
            self.clock = Clock()
            self.actor_runtime = ActorRuntime()
            self.settlement_count = 0
            self._settled_to = 0

        def sync(self):
            return []

        def settle_until(self, target, *, max_moments=None):
            self.settlement_count += 1
            if self.settlement_count == 1:
                self.clock.value = 10
                self.actor_runtime.pending = True
            else:
                self.clock.value = target
            self._settled_to = self.clock.value
            return []

    world = World()
    coordinator = WorldRuntimeCoordinator(world)
    with ThreadPoolExecutor(max_workers=2) as pool:
        advancing = pool.submit(coordinator.advance_by, 60)
        assert inference_started.wait(timeout=5)
        observed = pool.submit(
            coordinator.read, "concurrent-read", world.clock.seconds
        ).result(timeout=2)
        assert observed == 10
        release_inference.set()
        assert advancing.result(timeout=5) == 60

    assert world.clock.seconds() == 60
