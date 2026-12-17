"""A declared read cannot create uploaded/shared file handles on disk."""

import pytest
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError


def test_queries_cannot_write_or_share_files_but_can_read_existing_upload(tmp_path):
    world = World()
    store = ScopedDocumentStore(tmp_path / "files")
    world.ctx.documents = store
    handle = store.put(
        owner_id="resident",
        app_id="office",
        display_name="note.txt",
        mime="text/plain",
        content=b"original",
        world_time=world.clock.iso(),
    )["document_id"]
    plugin = Plugin()

    @plugin.query("office.files")
    def files(ctx, request):
        if request.payload["operation"] == "put":
            return ctx.files.put("new.txt", b"mutation")
        if request.payload["operation"] == "share":
            return ctx.files.share(handle, "other-app")
        return {"text": ctx.files.read(handle).decode()}

    runtime = install_plugin(
        world, plugin, package_id="office", binding={"app_id": "office"}
    )
    baseline = {
        p.relative_to(store.root): p.read_bytes()
        for p in store.root.rglob("*")
        if p.is_file()
    }
    for op in ("put", "share"):
        with pytest.raises(PluginError) as caught:
            runtime.query("office.files", {"operation": op}, actor_id="resident")
        assert caught.value.code == "transaction_required"
    assert runtime.query(
        "office.files", {"operation": "read"}, actor_id="resident"
    ) == {"text": "original"}
    assert {
        p.relative_to(store.root): p.read_bytes()
        for p in store.root.rglob("*")
        if p.is_file()
    } == baseline
