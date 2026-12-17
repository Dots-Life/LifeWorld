"""Presentation failures survive browser caches, state cuts and recovery."""

from copy import deepcopy
from dataclasses import replace

import pytest

from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.gui.declarative_renderer import DeclarativePackageRenderer
from lifeworld.kernel.component_faults import ComponentUnavailable, component_health
from lifeworld.package_runtime.renderer import renderer_class

pytest_plugins = ("tests.test_plugin_app_errors",)


def python_renderer(world, service, body, *, identity="repair"):
    package = world.apps["repair"]._package_manifest
    (package.package_root / "src/repair_renderer.py").write_text(
        "from worldengine_sdk._gui.renderer import BaseRenderer\n"
        "class Renderer(BaseRenderer):\n"
        f"    app_id = {identity!r}\n"
        "    def render(self, page, **params):\n"
        f"        {body}\n"
    )
    package = replace(package, renderer="repair_renderer:Renderer")
    world.apps["repair"]._package_manifest = package
    return renderer_class(package)(world, service)


def test_python_renderer_incident_survives_state_store_and_new_cache(
    app_service, tmp_path
):
    world, service = app_service
    renderer = python_renderer(world, service, 'raise RuntimeError("template bug")')
    store = WorldStateStore.create(tmp_path / "durable", world.snapshot())
    before = world.get_system("plugins").snapshot()
    with pytest.raises(ComponentUnavailable) as raised:
        renderer.render("index")
    incident = raised.value.incident_id
    assert component_health(world)["failures"][0]["kind"] == "renderer"
    assert store.needs_semantic_save(world)
    store.save(world)
    store.close()
    reopened, saved = WorldStateStore.open(tmp_path / "durable")
    world.restore(saved)
    with pytest.raises(ComponentUnavailable) as repeated:
        renderer_class(world.apps["repair"]._package_manifest)(world, service)
    assert repeated.value.incident_id == incident
    assert world.get_system("plugins").snapshot() == before
    assert service.adapter.read_view("repair", "quote", {"outcome": "okay"}) == {
        "status": "available"
    }
    assert component_health(world)["failure_count"] == 1
    with pytest.raises(ValueError, match="current renderer incident"):
        world.renderer_failures.retry("repair", "different")
    world.renderer_failures.retry("repair", incident)
    assert reopened.needs_semantic_save(world)
    reopened.save(world)
    world.restore(world.snapshot())
    assert component_health(world)["active_count"] == 0
    with pytest.raises(ComponentUnavailable):
        renderer.render("index")
    assert component_health(world)["failure_count"] == 2
    reopened.close()


def test_renderer_declaration_failure_has_an_owner(app_service):
    world, service = app_service
    with pytest.raises(ComponentUnavailable):
        python_renderer(world, service, 'return "hello"', identity="another-app")
    health = component_health(world)
    assert health["active_count"] == 1
    assert health["failures"][0]["instance_id"] == "repair"


def test_template_failure_blocks_only_its_presentation(app_service):
    world, service = app_service
    package = world.apps["repair"]._package_manifest
    (package.client_root() / "index.html").write_text("{{ 1 / 0 }}")
    renderer = DeclarativePackageRenderer(world, service, package)
    with pytest.raises(ComponentUnavailable):
        renderer.render("index")
    with pytest.raises(ComponentUnavailable):
        renderer.action("book", {"outcome": "okay"})
    assert component_health(world)["failure_count"] == 1
    assert world.apps["repair"]._failure is None
    assert world.kernel.status == "RUNNING"
    broken = deepcopy(world.renderer_failures.snapshot())
    broken["repair"]["package_digest"] = "wrong"
    with pytest.raises(ValueError, match="installed package"):
        world.renderer_failures.restore(broken)


def test_upstream_app_failure_keeps_its_own_identity(app_service):
    from lifeworld.server.service import ToolError

    world, service = app_service
    package = world.apps["repair"]._package_manifest
    renderer = DeclarativePackageRenderer(world, service, package)
    with pytest.raises(ToolError):
        renderer.action("plain_error", {})
    health = component_health(world)
    assert health["failure_count"] == 1
    assert health["failures"][0]["kind"] == "app"
    assert world.renderer_failures.snapshot() == {}
