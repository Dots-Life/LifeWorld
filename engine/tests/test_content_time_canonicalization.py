"""Actual content writes must give GUI/CLI instants identical record truth.

No score predicate, string comparator or historical trial is rewritten here.
"""

import json
import shutil
import subprocess
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.plugins.packaging import load_entrypoint
from lifeworld.plugins.runtime import install_plugins
from lifeworld.verifier.record_projection import project_one
from worldengine_sdk import PluginError

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = (
    "living-facilities",
    "living-appointments-shiguang",
    "living-appointments-huian",
)
START, END = "2026-10-09T15:30:00+08:00", "2026-10-09T16:00:00+08:00"


def build(*, isolated=False, extra=()):
    world = register_canonical_systems(
        World(seed=67, epoch=datetime.fromisoformat("2026-09-29T09:00:00+08:00"))
    )
    descriptors = []
    for name in ("living-talk", "living-calendar", *PROVIDERS, *extra):
        path = ROOT / "packages/organization" / name / "1.0.0"
        spec = json.loads((path / "worldengine.json").read_text())
        if isolated:
            from lifeworld.package_runtime.plugin import load_plugin

            plugin = load_plugin(path, spec["entrypoint"])
        else:
            plugin = load_entrypoint(path, spec["entrypoint"])()
        descriptors.append(
            dict(
                plugin=plugin,
                package_id=name,
                binding=spec["binding"],
                service_exports=spec["service_exports"],
                service_requirements=spec.get("service_requirements", {}),
                initialization_contracts=spec.get("initialization_contracts", {}),
            )
        )
    install_plugins(world, descriptors)
    return world, world.get_system("plugins").instances


def book_payload(runtime, start=START, end=END):
    resource = next(
        r for r in runtime.binding["catalog"] if r["kind"] in {"room", "appointment"}
    )
    return dict(
        title="产品周会" if runtime.instance_id == "living-facilities" else "到店预约",
        resource_ids=[resource["resource_id"]],
        start_at=start,
        end_at=end,
        people=1,
        visitors=False,
        notes="",
        meeting_id="",
        occurrence_id="",
        terms_accepted=True,
        request_key="book",
    )


def call(runtime, name, payload, actor="wang_ning"):
    return runtime.command(name, payload, actor_id=actor)


def rows(runtime, table):
    return [r["data"] for r in runtime.state["records"].get(table, {}).values()]


def select(world, instance, table, where, field="", reducer="count", values=None):
    return project_one(
        world,
        dict(
            source=dict(kind="package", instance_id=instance, record_type=table),
            where=where,
            field=field,
            reducer=reducer,
            at="current",
        ),
        "wang_ning",
        values,
    )["value"]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "start,end",
    [
        (START, END),
        ("2026-10-09T15:30+08:00", "2026-10-09T16:00+08:00"),
        ("2026-10-09T07:30Z", "2026-10-09T08:00:00.000000+00:00"),
    ],
)
def test_booking_change_capacity_subscription_and_strict_truth(provider, start, end):
    world, services = build()
    runtime = services[provider]
    old = call(
        runtime,
        "facility.book",
        book_payload(runtime, "2026-10-09T14:00+08:00", "2026-10-09T14:30+08:00"),
    )
    world.settle_until(0)
    changed = call(
        runtime,
        "facility.change",
        dict(
            book_payload(runtime, start, end),
            booking_id=old["booking_id"],
            expected_revision=old["revision"],
            request_key="change",
        ),
    )
    assert changed["booking_id"] == old["booking_id"]
    assert (changed["start_at"], changed["end_at"]) == (START, END)
    assert len(rows(runtime, "bookings")) == 1
    claim = next(r for r in rows(runtime, "capacity_claims") if r["status"] == "active")
    assert (claim["start_at"], claim["end_at"]) == (START, END)
    world.settle_until(0)
    call(
        runtime,
        "facility.add_calendar",
        dict(
            booking_id=changed["booking_id"],
            expected_revision=changed["revision"],
            request_key="subscribe",
        ),
    )
    world.settle_until(0)
    assert (
        select(
            world,
            provider,
            "bookings",
            dict(start_at=START, end_at=END, status="confirmed"),
        )
        == 1
    )
    assert (
        select(
            world,
            "living-calendar",
            "sources",
            dict(provider_id=provider, start_at=START, end_at=END, subscribed=True),
        )
        == 1
    )
    assert (
        select(
            world,
            "living-calendar",
            "events",
            dict(
                source_service_id=provider,
                start_at=START,
                end_at=END,
                status="confirmed",
            ),
        )
        == 1
    )
    assert (
        select(world, provider, "bookings", dict(start_at="2026-10-09T15:45:00+08:00"))
        == 0
    )
    # Equality stays strict, including strings that look like timestamps.
    assert (
        select(world, provider, "bookings", dict(start_at="2026-10-09T15:30+08:00"))
        == 0
    )
    assert not world.kernel.faulted
    assert all(service.failure is None for service in services.values())


def gui_payload(operation, values, app_id, record=None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the actual frontend payload integration")
    schema = {
        "type": "object",
        "properties": {
            k: {
                "type": "boolean"
                if isinstance(v, bool)
                else "integer"
                if isinstance(v, int)
                else "array"
                if isinstance(v, list)
                else "string",
                **({"items": {"type": "string"}} if isinstance(v, list) else {}),
            }
            for k, v in values.items()
        },
    }
    script = f"""import {{payload}} from {json.dumps((ROOT / "tools/frontend/synthetic/src/forms.js").as_uri())};
import {{session}} from {json.dumps((ROOT / "tools/frontend/synthetic/src/api.js").as_uri())};
import fs from 'node:fs';
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
session.config = {{app_id: input.app}};
console.log(JSON.stringify(payload({{name: input.operation, input_schema: input.schema}}, input.values, input.record)));
"""
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script],
        input=json.dumps(
            dict(
                app=app_id,
                operation=operation,
                schema=schema,
                values=values,
                record=record or {},
            )
        ),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return {**json.loads(completed.stdout), "request_key": "gui-submit"}


def test_actual_gui_payload_and_isolated_business_worker():
    world, services = build(isolated=True)
    runtime = services["living-facilities"]
    payload = gui_payload(
        "book",
        book_payload(runtime, "2026-10-09T15:30", "2026-10-09T16:00"),
        "workplace",
    )
    assert payload["start_at"] == "2026-10-09T15:30+08:00"
    booking = call(runtime, "facility.book", payload)
    assert (booking["start_at"], booking["end_at"]) == (START, END)
    world.settle_until(0)
    assert (
        select(world, "living-facilities", "bookings", dict(start_at=START, end_at=END))
        == 1
    )


def event_payload(start=START, end=END):
    return dict(
        event_id="personal",
        title="安排",
        start_at=start,
        end_at=end,
        location="海岚",
        notes="",
        reminder_minutes=15,
        request_key="event",
    )


def test_personal_event_create_update_import_due_date_and_real_precision():
    world, services = build()
    calendar = services["living-calendar"]
    value = gui_payload(
        "event_create", event_payload("2026-10-09T15:30", "2026-10-09T16:00"), "daybook"
    )
    call(calendar, "agenda.event_create", value)
    event = calendar.query("agenda.home", {}, actor_id="wang_ning")["events"][0]
    assert (event["start_at"], event["end_at"]) == (START, END)
    call(
        calendar,
        "agenda.event_update",
        dict(
            event_payload("2026-10-09T07:30Z", "2026-10-09T08:00Z"),
            expected_revision=event["revision"],
        ),
    )
    assert (
        select(world, "living-calendar", "events", dict(start_at=START, end_at=END))
        == 1
    )
    imported = dict(
        event_payload("2026-10-09T07:30:00.123Z", "2026-10-09T08:00:00.456Z"),
        event_id="imported",
        source_app_id="appointments",
        source_record_id="reference",
    )
    call(calendar, "agenda.import_copy", imported)
    assert (
        select(
            world,
            "living-calendar",
            "events",
            dict(event_id="imported"),
            "start_at",
            "single",
        )
        == "2026-10-09T15:30:00.123000+08:00"
    )
    for identifier, due, expected in [
        ("minute", "2026-10-09T15:30+08:00", START),
        ("utc", "2026-10-09T07:30Z", START),
        ("undated", "", ""),
    ]:
        call(
            calendar,
            "agenda.task_create",
            dict(
                task_id=identifier,
                title="待办",
                due_at=due,
                notes="",
                request_key=identifier,
            ),
        )
        assert (
            select(
                world,
                "living-calendar",
                "tasks",
                dict(task_id=identifier),
                "due_at",
                "single",
            )
            == expected
        )


@pytest.mark.parametrize(
    "start,error",
    [
        ("2026-10-09T15:30", "timezone_required"),
        ("2026-10-09T15:30:00.001+08:00", "time_step"),
        ("not-a-date", "invalid_time"),
    ],
)
def test_bad_or_non_slot_inputs_do_not_mutate_or_fault(start, error):
    world, services = build()
    runtime = services["living-facilities"]
    before = deepcopy(runtime.state["records"])
    with pytest.raises(PluginError) as result:
        call(runtime, "facility.book", book_payload(runtime, start))
    assert result.value.code == error
    assert runtime.state["records"] == before
    assert not world.kernel.faulted


@pytest.mark.parametrize(
    "provider",
    [
        "living-dining",
        "living-dining-jingting",
        "living-dining-hepan",
        "living-dining-beiyuan",
    ],
)
def test_dining_quote_stores_equivalent_offsets_in_store_time(provider):
    world, services = build(extra=("living-bank-service", provider))
    runtime = services[provider]
    store = runtime.binding["store"]
    table, menu = store["tables"][0], store["menus"][0]
    payload = dict(
        booking_id="",
        table_id=table["table_id"],
        menu_id=menu["menu_id"],
        adults=1,
        children=0,
        dietary="",
        request_key="quote",
    )
    for stamp in [
        "2026-10-17T18:30+08:00",
        "2026-10-17T18:30:00+08:00",
        "2026-10-17T10:30Z",
    ]:
        result = call(runtime, "dining.quote", dict(payload, start_at=stamp))
        assert result["start_at"] == "2026-10-17T18:30:00+08:00"
        assert (
            select(
                world,
                provider,
                "quotes",
                dict(quote_id=result["quote_id"]),
                "start_at",
                "single",
            )
            == result["start_at"]
        )
    assert len({r["end_at"] for r in rows(runtime, "quotes")}) == 1
    assert not world.kernel.faulted
