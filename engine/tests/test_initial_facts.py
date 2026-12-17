"""Generic provider initialization has the same atomic and source boundaries."""

from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.kernel.component_faults import ComponentUnavailable
from lifeworld.package_runtime.plugin import load_plugin
from lifeworld.plugins.initialization import sourced_fact
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import PluginError

SCHEMA = {
    "type": "object",
    "properties": {"quantity": {"type": "integer", "minimum": 0}},
    "required": ["quantity"],
    "additionalProperties": False,
}
CONTRACTS = {"opening": {"contributors": ["person"], "input_schema": SCHEMA}}


def facts():
    return [
        sourced_fact(
            {
                "kind": "person",
                "ref": "lin",
                "package_id": "lin-persona",
                "content_digest": "a" * 64,
                "instance_id": "",
            },
            "owned-clothes",
            {"contract": "opening", "payload": {"quantity": 2}},
        )
    ]


def install(tmp_path, *, mode="okay", initial=None, contracts=None):
    root = tmp_path / "provider"
    (root / "src").mkdir(parents=True)
    (
        root / "src/provider.py"
    ).write_text(f"""from worldengine_sdk import Plugin, PluginError
SCHEMA = {SCHEMA!r}
def create():
    plugin = Plugin().record("clothes", SCHEMA)
    @plugin.initialize()
    def start(ctx):
        with ctx.transaction() as tx:
            for fact in ctx.initial_facts("opening"):
                if fact["source"]["ref"] != "lin":
                    raise PluginError("subject_mismatch", "衣物归属不符")
                tx.records.insert("clothes", fact["key"], fact["payload"])
                if {mode!r} != "unaccepted":
                    tx.accept_initial_fact(fact["fact_id"])
                if {mode!r} == "rejected":
                    raise PluginError("business_rejected", "数量与入库单不符")
            return tx.finish()
    @plugin.command("opening.read")
    def read(ctx, request):
        return {{"facts": ctx.initial_facts("opening")}}
    @plugin.command("opening.accept")
    def accept(ctx, request):
        with ctx.transaction() as tx:
            tx.accept_initial_fact(request.payload["fact_id"])
            return tx.finish()
    return plugin
""")
    world = World(seed=10)
    runtime = install_plugin(
        world,
        load_plugin(root, "provider:create"),
        package_id="laundry",
        binding={"actor_id": "lin"},
        initial_facts=facts() if initial is None else initial,
        initialization_contracts=CONTRACTS if contracts is None else contracts,
        initialize=False,
    )
    return world, runtime


def test_provider_initial_facts_commit_and_restore_with_source(tmp_path):
    world, runtime = install(tmp_path)
    runtime.initialize()
    saved = world.snapshot()
    assert runtime.state["records"]["clothes"]["owned-clothes"]["data"] == {
        "quantity": 2
    }
    accepted = runtime.state["initial_fact_receipts"]
    assert set(accepted) == {facts()[0]["fact_id"]}
    assert next(iter(accepted.values()))["source"]["package_id"] == "lin-persona"
    world.restore(saved)
    before = world.kernel.event_store.position
    runtime.initialize()
    assert world.kernel.event_store.position == before
    broken = deepcopy(runtime.snapshot())
    broken["state"]["initial_fact_receipts"] = {}
    with pytest.raises(ValueError, match="receipts"):
        runtime.restore(broken)
    for command, payload in [
        ("opening.read", {}),
        ("opening.accept", {"fact_id": facts()[0]["fact_id"]}),
    ]:
        with pytest.raises(PluginError) as raised:
            runtime.command(command, payload, actor_id="lin")
        assert raised.value.code == "initialization_closed"
    assert world.kernel.status == "RUNNING"
    assert runtime.state["initial_fact_receipts"] == accepted


@pytest.mark.parametrize(
    "mode,code",
    [("rejected", "business_rejected"), ("unaccepted", "service_unavailable")],
)
def test_rejected_or_unhandled_facts_cannot_leave_partial_opening(tmp_path, mode, code):
    world, runtime = install(tmp_path, mode=mode)
    with pytest.raises(
        ComponentUnavailable if mode == "unaccepted" else PluginError
    ) as raised:
        runtime.initialize()
    assert raised.value.code == code
    assert runtime.state["records"] == {}
    assert runtime.state["initial_fact_receipts"] == {}
    assert runtime.state["initialized"] is False
    assert world.kernel.event_store.position == -1
    assert world.kernel.status == "RUNNING"


@pytest.mark.parametrize(
    "changed", ["kind", "schema", "duplicate", "digest", "contract"]
)
def test_invalid_initial_facts_fail_before_provider_code(tmp_path, changed):
    rows = facts()
    if changed == "kind":
        rows[0]["source"]["kind"] = "organization"
        rows[0] = sourced_fact(
            rows[0]["source"],
            rows[0]["key"],
            {"contract": "opening", "payload": rows[0]["payload"]},
        )
    elif changed == "schema":
        rows[0] = sourced_fact(
            rows[0]["source"],
            rows[0]["key"],
            {"contract": "opening", "payload": {"quantity": 2, "approved": True}},
        )
    elif changed == "duplicate":
        rows *= 2
    elif changed == "digest":
        rows[0]["payload"]["quantity"] = 99
    else:
        rows[0] = sourced_fact(
            rows[0]["source"],
            rows[0]["key"],
            {"contract": "missing", "payload": rows[0]["payload"]},
        )
    with pytest.raises(ValueError):
        install(tmp_path, initial=rows)


def test_personal_facts_are_selected_without_task_payload_overrides(tmp_path):
    import json
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.task_package.content_packages import LoadedContentPackage
    from lifeworld.task_package.initial_facts import bind_initial_facts

    (tmp_path / "persona.json").write_text(json.dumps({"persona_id": "lin"}))
    (tmp_path / "initial-facts.json").write_text(
        json.dumps(
            {"owned-clothes": {"contract": "opening", "payload": {"quantity": 2}}}
        )
    )
    person = LoadedContentPackage(
        kind="persona",
        reference="persona://lin@1",
        root=tmp_path,
        manifest={
            "package_id": "lin-persona",
            "persona": "persona.json",
            "initial_facts": "initial-facts.json",
        },
        content_digest="a" * 64,
    )
    selection = [
        {
            "source": {"kind": "person", "ref": "lin"},
            "fact": "owned-clothes",
            "provider": "laundry",
        }
    ]
    provider = {
        "instance_id": "laundry",
        "initialization_contracts": CONTRACTS,
        "initial_facts": [],
    }
    bind_initial_facts(selection, [person, person], [provider])
    assert provider["initial_facts"] == facts()
    for invalid in [
        selection * 2,
        [{**selection[0], "payload": {"quantity": 99}}],
        [{**selection[0], "source": {"kind": "person", "ref": "another"}}],
        [{**selection[0], "provider": "absent"}],
    ]:
        with pytest.raises(AppPackageError):
            bind_initial_facts(invalid, [person], [{**provider, "initial_facts": []}])


def test_removed_raw_state_installation_is_rejected():
    from lifeworld.plugins.runtime import install_plugins
    from worldengine_sdk import Plugin

    world = World()
    with pytest.raises(PluginError, match="Unknown provider installation fields"):
        install_plugins(
            world, [{"plugin": Plugin(), "package_id": "laundry", "initial_state": {}}]
        )
    assert not world.ctx.has_system("plugins")


def test_matching_receipt_text_without_a_commit_cannot_restore_as_initialized(tmp_path):
    from lifeworld.plugins.initialization import receipt

    _world, runtime = install(tmp_path)
    snapshot = runtime.snapshot()
    snapshot["state"]["initialized"] = True
    snapshot["state"]["initial_fact_receipts"] = {
        fact["fact_id"]: receipt(fact) for fact in facts()
    }
    with pytest.raises(PluginError, match="committed source"):
        runtime.restore(snapshot)
    assert runtime.state["initialized"] is False


@pytest.mark.parametrize("subject", ["organization:linen", "LINEN-001"])
def test_organization_facts_are_scoped_to_their_declared_owner(tmp_path, subject):
    import json
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.core.events import ENGINE_VERSION
    from lifeworld.task_package.content_packages import load_content_package_directory
    from lifeworld.task_package.initial_facts import bind_initial_facts

    definitions = {"opening-stock": {"contract": "opening", "payload": {"quantity": 8}}}
    (tmp_path / "initial-facts.json").write_text(
        json.dumps({subject: definitions})
    )
    (tmp_path / "package.json").write_text(json.dumps(dict(
        schema_id="lifeworld.organization-package", engine_version=ENGINE_VERSION,
        package_id="linen", version="1", description="Fixture linen supplier", actor_roles=[],
        app_dependencies=[], world_overlay="world-overlay.json", initial_facts="initial-facts.json")))
    (tmp_path / "world-overlay.json").write_text(json.dumps(dict(
        schema_id="lifeworld.world-overlay", engine_version=ENGINE_VERSION, overlay_id="linen",
        scope="organization", operations=[dict(operation="add", collection="organizations",
            data=dict(organization_id=subject, name="Linen supplier", kind="service", place_id=""))])))
    organization = load_content_package_directory(tmp_path, reference="organization://linen@1")
    selection = [
        dict(
            source=dict(kind="organization", ref=subject),
            fact="opening-stock",
            provider="store",
        )
    ]
    provider = dict(
        instance_id="store",
        initialization_contracts={
            "opening": dict(contributors=["organization"], input_schema=SCHEMA)
        },
        initial_facts=[],
    )
    bind_initial_facts(
        selection,
        [],
        [provider],
        organizations=[organization],
        ownership={"linen": {subject}},
    )
    received = provider["initial_facts"][0]
    assert received["source"] == dict(
        kind="organization",
        ref=subject,
        package_id="linen",
        instance_id="linen",
        content_digest=organization.content_digest,
    )
    assert received["payload"] == {"quantity": 8}
    for owner in [{}, {"linen": {"organization:another"}}]:
        with pytest.raises(AppPackageError, match="outside"):
            bind_initial_facts(
                selection,
                [],
                [{**provider, "initial_facts": []}],
                organizations=[organization],
                ownership=owner,
            )
    with pytest.raises(AppPackageError, match="uninstalled"):
        bind_initial_facts(
            [{**selection[0], "source": dict(kind="person", ref=subject)}],
            [],
            [{**provider, "initial_facts": []}],
            organizations=[organization],
            ownership={"linen": {subject}},
        )
    with pytest.raises(AppPackageError, match="requires source"):
        bind_initial_facts(
            [dict(persona_id="linen", fact="opening-stock", provider="store")],
            [],
            [provider],
        )
