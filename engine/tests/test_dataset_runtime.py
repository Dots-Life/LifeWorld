from tests.kernel_replay import replay_domain_tail
from tests.failstop_assertions import assert_failed_world
from lifeworld.kernel import WorldFaultedError
import json
from copy import deepcopy

import pytest

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.core.world import World
from lifeworld.datasets.artifacts import publish_dataset
from lifeworld.datasets.runtime import install_datasets
from lifeworld.domain.capacity import CapacitySystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.domain.organizations import OrganizationSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError
from worldengine_sdk.datasets import Datasets


def object_schema(properties):
    return dict(
        type="object",
        properties=properties,
        required=list(properties),
        additionalProperties=False,
    )


TEXT = {"type": "string"}
CUSTOMER = object_schema(
    dict(id=TEXT, organization_id=TEXT, name=TEXT, email=TEXT, secret=TEXT)
)
VISIT = object_schema(
    dict(id=TEXT, organization_id=TEXT, customer_id=TEXT, status=TEXT)
)


def artifact(tmp_path, count=2, *, with_dates=False):
    source = tmp_path / "source"
    source.mkdir()
    customers = [
        dict(
            id=f"c{i:05}",
            organization_id="east" if i % 2 == 0 else "west",
            name=f"Customer {i}",
            email=f"c{i}@example.test",
            secret="private",
        )
        for i in range(count)
    ]
    tables = {
        "customers": dict(
            source="customers.jsonl",
            primary_key="id",
            schema=CUSTOMER,
            indexes=[["organization_id"]],
            unique=[["email"]],
        ),
        "visits": dict(
            source="visits.jsonl",
            primary_key="id",
            schema=VISIT,
            indexes=[["organization_id"], ["customer_id"]],
            foreign_keys=[
                dict(fields=["customer_id"], table="customers", target_fields=["id"])
            ],
        ),
    }
    if with_dates:
        tables["customers"]["schema"] = deepcopy(CUSTOMER)
        tables["customers"]["schema"]["properties"]["birthday"] = {
            "type": "string",
            "format": "date",
        }
        tables["customers"]["schema"]["required"].append("birthday")
        tables["customers"]["indexes"].append(["birthday"])
        for row in customers:
            row["birthday"] = "1990-03-05"
    (source / "dataset.json").write_text(
        json.dumps(
            dict(
                schema_id="lifeworld.dataset",
                engine_version=ENGINE_VERSION,
                dataset_id="clinic",
                revision="r1",
                tables=tables,
            )
        )
    )
    (source / "customers.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in customers)
    )
    (source / "visits.jsonl").write_text(
        json.dumps(
            dict(id="v1", organization_id="east", customer_id="c00000", status="booked")
        )
        + "\n"
    )
    return publish_dataset(source, tmp_path / "published")


def plan_for(loaded, *, overlay=()):
    def view(table, organization="east", writable=True, fields="*"):
        return dict(
            dataset_id="clinic",
            table=table,
            where={"organization_id": organization},
            fields=fields,
            writable=writable,
            owner_ref=organization,
        )

    return dict(
        datasets=[dict(**loaded.lock(), path=str(loaded.root))],
        views={
            "package:clinic": {
                "customers": view("customers"),
                "visits": view("visits"),
            },
            "package:partner": {"customers": view("customers")},
            "organization:east": {"customers": view("customers")},
            "app:clinic": {
                "customers": view(
                    "customers",
                    writable=False,
                    fields=["id", "organization_id", "name"],
                )
            },
            "organization:west": {"customers": view("customers", "west")},
        },
        overlay=list(overlay),
        content_digest="fixture-plan",
    )


def package():
    plugin = Plugin().record("notes", object_schema({"value": TEXT}))

    @plugin.command("clinic.change")
    def change(ctx, request):
        with ctx.transaction() as tx:
            for row in request.payload.get("changes", []):
                view = tx.datasets.view(row["view"])
                operation = row["operation"]
                kwargs = (
                    {"expected_revision": row["expected_revision"]}
                    if "expected_revision" in row
                    else {}
                )
                if operation == "delete":
                    view.delete(row["key"], **kwargs)
                else:
                    getattr(view, operation)(row["key"], row["data"], **kwargs)
            if request.payload.get("note"):
                tx.records.insert("notes", "note", {"value": "created"})
                tx.schedule(key="finish", at_sec=ctx.now_sec + 10, handler="finish")
                tx.command(
                    "capacity.reserve",
                    dict(resource_id="room", reservation_id="r1", quantity=1),
                )
            if request.payload.get("reject"):
                tx.command(
                    "capacity.reserve",
                    dict(resource_id="room", reservation_id="r2", quantity=100),
                )
            if request.payload.get("crash"):
                raise RuntimeError("package failure")
            return tx.finish({"count": ctx.datasets.view("customers").count()})

    @plugin.on_timer("finish")
    def finish(ctx, timer):
        with ctx.transaction() as tx:
            tx.datasets.view("visits").update("v1", {"status": "done"})
            return tx.finish()

    return plugin


def world_for(plan):
    world = World(seed=41)
    world.register_system(ResourceSystem(world.ctx))
    world.register_system(CapacitySystem(world.ctx)).add_resource(
        "room", "clinic", "room", 1
    )
    world.register_system(OrganizationSystem(world.ctx)).add(
        "east", "East clinic", "clinic"
    )
    datasets = install_datasets(world, deepcopy(plan))
    runtime = install_plugin(
        world,
        package(),
        package_id="clinic",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    return world, datasets, runtime


def change(view, operation, key, data=None, **kwargs):
    return dict(view=view, operation=operation, key=key, data=data, **kwargs)


def test_indexed_scope_projection_pagination_and_immutable_base(tmp_path):
    loaded = artifact(tmp_path, count=1100)
    world, datasets, _runtime = world_for(plan_for(loaded))
    client = Datasets(world.ctx, owner_key="app:clinic").view("customers")
    assert client.count() == 550
    assert client.get("c00001") is None
    first = client.list(limit=3)
    assert [row.key for row in first.items] == ["c00000", "c00002", "c00004"]
    assert first.items[0].revision == 0
    assert "secret" not in first.items[0].data
    assert client.list(limit=2, cursor=first.next_cursor).items[0].key == "c00006"
    with pytest.raises(PluginError, match="scope"):
        client.list(where={"organization_id": "west"})
    with pytest.raises(PluginError) as error:
        client.list(where={"name": "Customer 0"})
    assert error.value.code == "dataset_filter_not_indexed"
    with pytest.raises(PluginError):
        Datasets(world.ctx, owner_key="app:unknown").view("customers")
    with pytest.raises(PluginError):
        client.insert("x", {})
    with pytest.raises(PluginError):
        Datasets(world.ctx, owner_key="organization:west").view("customers").list(
            cursor=first.next_cursor
        )
    snapshot = datasets.snapshot()
    assert snapshot["delta"] == []
    assert len(json.dumps(snapshot)) < 1000
    table = datasets.tables[("clinic", "customers")]
    with pytest.raises(Exception, match="readonly"):
        table.connection.execute(f"DELETE FROM {table.base}")


def test_task_changes_and_two_world_deltas_remain_independent(tmp_path):
    loaded = artifact(tmp_path)
    plan = plan_for(
        loaded,
        overlay=[
            dict(
                dataset_id="clinic",
                table="customers",
                operation="update",
                key="c00000",
                data={"name": "Task opening"},
                expected_revision=0,
            )
        ],
    )
    world, datasets, runtime = world_for(plan)
    other, other_data, _ = world_for(plan)
    assert datasets.get("package:clinic", "customers", "c00000").revision == 1
    runtime.command(
        "clinic.change",
        {
            "changes": [
                change(
                    "customers",
                    "update",
                    "c00000",
                    {"name": "Runtime"},
                    expected_revision=1,
                )
            ]
        },
    )
    assert datasets.get("package:clinic", "customers", "c00000").revision == 2
    assert (
        other_data.get("package:clinic", "customers", "c00000").data["name"]
        == "Task opening"
    )
    assert (
        datasets.get("package:partner", "customers", "c00000").data["name"] == "Runtime"
    )
    assert len(datasets.snapshot()["delta"]) == 1
    assert "Task opening" not in json.dumps(datasets.snapshot())
    organizations = world.get_system("organizations")
    assert (
        organizations.private_view(["east"], ["customers"])["east"]["customers"][
            "items"
        ][0]["data"]["name"]
        == "Runtime"
    )
    assert "private_data" not in organizations.snapshot()
    del other


def test_business_rejection_invalidates_world_rows_records_events_and_timer(tmp_path):
    loaded = artifact(tmp_path)
    world, datasets, runtime = world_for(plan_for(loaded))
    deepcopy(world.snapshot())
    request = dict(
        changes=[change("customers", "update", "c00000", {"name": "Changed"})],
        note=True,
        reject=True,
    )
    with pytest.raises(PluginError) as error:
        runtime.command("clinic.change", request)
    assert error.value.code == "service_unavailable"
    assert_failed_world(world, "capacity")


def test_commit_constraint_rejection_and_temporarily_dangling_foreign_key(tmp_path):
    loaded = artifact(tmp_path)
    world, datasets, runtime = world_for(plan_for(loaded))
    deepcopy(world.snapshot())
    with pytest.raises(PluginError) as error:
        runtime.command(
            "clinic.change",
            dict(changes=[change("customers", "delete", "c00000")], note=True),
        )
    assert error.value.code == "service_unavailable"
    assert_failed_world(world, "referenced")
    world, datasets, runtime = world_for(plan_for(loaded))
    changes = [
        change("visits", "insert", "v2", dict(customer_id="c2", status="booked")),
        change(
            "customers",
            "insert",
            "c2",
            dict(name="New", email="new@example.test", secret="private"),
        ),
    ]
    runtime.command("clinic.change", {"changes": changes})
    assert datasets.get("package:clinic", "visits", "v2").data["customer_id"] == "c2"
    with pytest.raises(PluginError) as error:
        runtime.command(
            "clinic.change",
            {
                "changes": [
                    change("customers", "update", "c2", {"email": "c0@example.test"})
                ]
            },
        )
    assert error.value.code == "service_unavailable"
    assert_failed_world(world, "duplicate")
    with pytest.raises(WorldFaultedError):
        datasets.get("package:clinic", "customers", "c2")


def test_snapshot_and_tail_restore_match_including_scheduled_completion(tmp_path):
    loaded = artifact(tmp_path)
    plan = plan_for(loaded)
    world, datasets, runtime = world_for(plan)
    before = world.snapshot()
    request = dict(
        changes=[change("customers", "update", "c00000", {"name": "Changed"})],
        note=True,
    )
    runtime.command("clinic.change", request, idempotency_key="submit")
    runtime.command("clinic.change", request, idempotency_key="submit")
    assert len(world.kernel.event_store.commits()) == 1
    checkpoint = world.snapshot()
    tail = world.kernel.event_store.tail(-1)
    restored, restored_data, _ = world_for(plan)
    restored.restore(checkpoint)
    replay, replay_data, _ = world_for(plan)
    replay_domain_tail(replay, before, tail)
    for current in (world, restored, replay):
        current.settle_until(10)
    assert datasets.snapshot() == restored_data.snapshot() == replay_data.snapshot()
    assert datasets.get("package:clinic", "visits", "v1").data["status"] == "done"
    changed_plan = deepcopy(plan)
    changed_plan["content_digest"] = "different-plan"
    mismatch, _, _ = world_for(changed_plan)
    with pytest.raises(WorldFaultedError):
        mismatch.restore(checkpoint)
    assert_failed_world(mismatch, "identical artifact locks")


def test_batch_commit_validator_rejection_faults_world(tmp_path):
    loaded = artifact(tmp_path)
    world, _, _ = world_for(plan_for(loaded))
    deepcopy(world.snapshot())
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "dataset.record.change",
                dict(
                    owner_key="package:clinic",
                    alias="customers",
                    operation="delete",
                    key="c00000",
                    data=None,
                    expected_revision=0,
                ),
            ),
        )
    )
    assert not result.ok and result.error_code == "service_unavailable"
    assert_failed_world(world, "referenced")


def test_package_failure_invalidates_world_dataset_without_hiding_fault(tmp_path):
    loaded = artifact(tmp_path)
    world, datasets, runtime = world_for(plan_for(loaded))
    before = datasets.snapshot()
    with pytest.raises(PluginError):
        runtime.command(
            "clinic.change",
            dict(
                changes=[change("customers", "update", "c00000", {"name": "Wrong"})],
                note=True,
                crash=True,
            ),
        )
    assert world.kernel.faulted
    assert datasets.snapshot() != before
    assert_failed_world(world, "package failure")
    assert "package failure" in runtime.diagnostics[-1]["traceback"]


def test_explicit_instance_owner_binding_selects_the_real_organization(tmp_path):
    loaded = artifact(tmp_path)
    world, datasets, _runtime = world_for(plan_for(loaded))
    west = install_plugin(
        world,
        package(),
        package_id="clinic",
        instance_id="west",
        binding=dict(operator_ref="west", dataset_owner="organization:west"),
    )
    west.command(
        "clinic.change",
        {
            "changes": [
                change("customers", "update", "c00001", {"name": "West updated"})
            ]
        },
    )
    assert (
        datasets.get("organization:west", "customers", "c00001").data["name"]
        == "West updated"
    )
    with pytest.raises(PluginError) as error:
        west.command(
            "clinic.change",
            {"changes": [change("customers", "update", "c00000", {"name": "Wrong"})]},
        )
    assert error.value.code == "dataset_scope_mismatch"
    invalid = install_plugin(
        world,
        package(),
        package_id="clinic",
        instance_id="invalid",
        binding=dict(operator_ref="east", dataset_owner="organization:west"),
    )
    with pytest.raises(PluginError) as error:
        invalid.command("clinic.change", {})
    assert error.value.code == "dataset_owner_binding"
    assert not world.kernel.faulted


def test_task_overlay_final_constraints_and_tombstone_revision(tmp_path):
    loaded = artifact(tmp_path)
    invalid = plan_for(
        loaded,
        overlay=[
            dict(
                dataset_id="clinic", table="customers", operation="delete", key="c00000"
            )
        ],
    )
    with pytest.raises(ValueError, match="referenced"):
        world_for(invalid)
    valid = plan_for(
        loaded,
        overlay=[
            dict(
                dataset_id="clinic", table="customers", operation="delete", key="c00000"
            ),
            dict(dataset_id="clinic", table="visits", operation="delete", key="v1"),
        ],
    )
    _world, datasets, runtime = world_for(valid)
    assert datasets.get("package:clinic", "customers", "c00000") is None
    runtime.command(
        "clinic.change",
        {
            "changes": [
                change(
                    "customers",
                    "insert",
                    "c00000",
                    dict(name="Reopened", email="again@example.test", secret="private"),
                )
            ]
        },
    )
    assert datasets.get("package:clinic", "customers", "c00000").revision == 2


def test_private_asset_bytes_follow_visible_row_and_existing_file_store(tmp_path):
    import hashlib
    from lifeworld.apps.document_store import ScopedDocumentStore

    source = tmp_path / "asset-source"
    source.mkdir()
    content = "体检报告：已复核。".encode()
    (source / "report.txt").write_bytes(content)
    schema = object_schema(
        dict(
            id=TEXT,
            organization_id=TEXT,
            place_ref={"type": ["string", "null"]},
            report_asset={"type": ["string", "null"]},
        )
    )
    table = dict(
        source="reports.jsonl",
        primary_key="id",
        schema=schema,
        partition_by=["organization_id"],
        authority_refs=[
            dict(path="/place_ref", target_kind="place", cardinality="one")
        ],
        asset_refs=[dict(path="/report_asset", cardinality="one")],
    )
    manifest = dict(
        schema_id="lifeworld.dataset",
        engine_version=ENGINE_VERSION,
        dataset_id="reports",
        revision="r1",
        tables={"reports": table},
        assets={
            "report": dict(
                path="report.txt",
                sha256=hashlib.sha256(content).hexdigest(),
                media_type="text/plain",
            )
        },
    )
    (source / "dataset.json").write_text(json.dumps(manifest))
    (source / "reports.jsonl").write_text(
        "\n".join(
            json.dumps(
                dict(
                    id=key, organization_id=org, place_ref=place, report_asset="report"
                )
            )
            for key, org, place in [
                ("east", "east", "clinic-east"),
                ("west", "west", "not-installed"),
            ]
        )
        + "\n"
    )
    with (source / "reports.jsonl").open("a") as rows:
        rows.write(
            json.dumps(
                dict(
                    id="without-report",
                    organization_id="east",
                    place_ref=None,
                    report_asset=None,
                )
            )
            + "\n"
        )
    loaded = publish_dataset(source, tmp_path / "artifacts")
    view = dict(
        dataset_id="reports",
        table="reports",
        where={"organization_id": "east"},
        fields="*",
        writable=True,
        owner_ref="east",
    )
    plan = dict(
        datasets=[dict(**loaded.lock(), path=str(loaded.root))],
        views={"package:clinic": {"reports": view}},
        overlay=[],
        content_digest="asset-plan",
    )
    world = World()
    # The unbound west partition references a place absent from this Task.
    datasets = install_datasets(
        world,
        plan,
        authority_exists=lambda kind, ref: (kind, ref) == ("place", "clinic-east"),
    )
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    plugin = Plugin()

    @plugin.command("clinic.report")
    def report(ctx, request):
        with ctx.transaction() as tx:
            if request.payload.get("place_ref"):
                tx.datasets.view("reports").update(
                    "east", {"place_ref": request.payload["place_ref"]}
                )
            content = ctx.datasets.view("reports").read_asset(
                "east", field="/report_asset"
            )
            handle = ctx.files.put("体检报告.txt", content, mime="text/plain")
            return tx.finish({"handle": handle["document_id"]})

    runtime = install_plugin(
        world, plugin, package_id="clinic", binding={"app_id": "clinic"}
    )
    output = runtime.command("clinic.report", {}, actor_id="user", app_id="clinic")
    assert (
        world.ctx.documents.read(output["handle"], owner_id="user", app_id="clinic")
        == content
    )
    with pytest.raises(PluginError) as error:
        runtime.command(
            "clinic.report", {"place_ref": "missing"}, actor_id="user", app_id="clinic"
        )
    assert error.value.code == "dataset_authority_reference"
    assert "east/place_ref" in str(error.value)
    assert datasets.get("package:clinic", "reports", "east").revision == 0
    with pytest.raises(PluginError) as absent:
        datasets.read_asset(
            "package:clinic", "reports", "without-report", field="/report_asset"
        )
    assert absent.value.code == "dataset_asset_reference"
    with pytest.raises(PluginError):
        datasets.read_asset("package:clinic", "reports", "west", field="/report_asset")


def test_large_base_query_uses_index_and_only_decodes_requested_page(
    tmp_path, monkeypatch
):
    import lifeworld.datasets.runtime as module

    loaded = artifact(tmp_path, count=20000)
    _world, datasets, _runtime = world_for(plan_for(loaded))
    table = datasets.tables[("clinic", "customers")]
    queries = []
    table.connection.set_trace_callback(queries.append)
    original = module.json.loads
    decoded = []

    def traced(text, *args, **kwargs):
        decoded.append(len(text))
        return original(text, *args, **kwargs)

    monkeypatch.setattr(module.json, "loads", traced)
    page = datasets.list("package:clinic", "customers", limit=25)
    assert len(page.items) == 25 and len(decoded) == 25
    query = next(query for query in queries if "UNION ALL" in query)
    explain = table.connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    assert any("SEARCH r USING INDEX index_" in row[-1] for row in explain)
    assert not any("SCAN r" in row[-1] for row in explain)
    assert datasets.snapshot()["delta"] == []


def test_cross_dataset_foreign_keys_and_independent_package_calls_share_one_commit(
    tmp_path,
):
    loaded = artifact(tmp_path)
    source = tmp_path / "appointments-source"
    source.mkdir()
    table = dict(
        source="appointments.jsonl",
        primary_key="id",
        schema=VISIT,
        indexes=[["organization_id"]],
        foreign_keys=[
            dict(
                fields=["customer_id"],
                table="customers",
                target_fields=["id"],
                dataset_ref=loaded.ref,
            )
        ],
    )
    manifest = dict(
        schema_id="lifeworld.dataset",
        engine_version=ENGINE_VERSION,
        dataset_id="appointments",
        revision="r1",
        tables={"appointments": table},
        dependencies=[dict(ref=loaded.ref, artifact_digest=loaded.artifact_digest)],
    )
    (source / "dataset.json").write_text(json.dumps(manifest))
    (source / "appointments.jsonl").write_text(
        json.dumps(
            dict(id="a1", organization_id="east", customer_id="c00000", status="booked")
        )
        + "\n"
    )
    appointments = publish_dataset(source, tmp_path / "published")
    plan = plan_for(loaded)
    plan["datasets"].append(dict(**appointments.lock(), path=str(appointments.root)))
    plan["views"]["package:clinic"]["appointments"] = dict(
        dataset_id="appointments",
        table="appointments",
        where={"organization_id": "east"},
        fields="*",
        writable=True,
        owner_ref="east",
    )
    world, datasets, runtime = world_for(plan)
    # Removing the local visit is insufficient: the other dataset still points
    # to the same customer, so the whole request must fail without publishing.
    world.snapshot()
    with pytest.raises(PluginError) as error:
        runtime.command(
            "clinic.change",
            {
                "changes": [
                    change("visits", "delete", "v1"),
                    change("customers", "delete", "c00000"),
                ]
            },
        )
    assert error.value.code == "service_unavailable"
    assert_failed_world(world, "referenced")
    world, datasets, runtime = world_for(plan)

    partner = Plugin()

    @partner.command("partner.rename")
    def rename(ctx, request):
        with ctx.transaction() as tx:
            row = tx.datasets.view("customers").update(
                "c00000", {"name": request.payload["name"]}
            )
            return tx.finish({"revision": row.revision})

    install_plugin(world, partner, package_id="partner")
    bridge = Plugin()

    @bridge.command("bridge.rename")
    def bridge_rename(ctx, request):
        with ctx.transaction() as tx:
            result = tx.command(
                "partner.rename",
                {"name": "From separate package"},
                instance_id="partner",
            )
            tx.command(
                "clinic.change",
                {
                    "changes": [
                        change("appointments", "update", "a1", {"status": "confirmed"})
                    ]
                },
                instance_id="clinic",
            )
            return tx.finish(result)

    caller = install_plugin(
        world,
        bridge,
        package_id="bridge",
        binding={
            "resources": {
                "partner.rename": ["plugin:partner"],
                "clinic.change": ["plugin:clinic"],
            }
        },
    )
    assert caller.command("bridge.rename", {}) == {"revision": 1}
    assert len(world.kernel.event_store.commits()) == 1
    assert (
        datasets.get("package:clinic", "customers", "c00000").data["name"]
        == "From separate package"
    )
    assert (
        datasets.get("package:clinic", "appointments", "a1").data["status"]
        == "confirmed"
    )


def test_snapshot_rejects_data_revision_older_than_task_opening(tmp_path):
    loaded = artifact(tmp_path)
    plan = plan_for(
        loaded,
        overlay=[
            dict(
                dataset_id="clinic",
                table="customers",
                operation="update",
                key="c00000",
                data={"name": "Opening"},
            )
        ],
    )
    _world, datasets, runtime = world_for(plan)
    runtime.command(
        "clinic.change",
        {"changes": [change("customers", "update", "c00000", {"name": "Changed"})]},
    )
    snapshot = datasets.snapshot()
    snapshot["delta"][0]["revision"] = 1
    with pytest.raises(ValueError, match="does not follow"):
        datasets.restore(snapshot)


def test_date_filter_uses_the_same_published_field_contract(tmp_path):
    loaded = artifact(tmp_path, with_dates=True)
    world, datasets, _runtime = world_for(plan_for(loaded))
    assert (
        datasets.count("package:clinic", "customers", where={"birthday": "1990-03-05"})
        == 1
    )
    with pytest.raises(PluginError) as error:
        datasets.list("package:clinic", "customers", where={"birthday": "1990-99-05"})
    assert error.value.code == "invalid_format"
    assert error.value.path == "where/birthday"
    assert not world.kernel.faulted
