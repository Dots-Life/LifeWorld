import pytest

from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelPort,
)
from lifeworld.assembly import register_canonical_systems
from lifeworld.authoring.contracts import capability, capabilities
from lifeworld.authoring.expressions import check_binding, resolve
from lifeworld.authoring.program import (
    execute_program,
    validate_program,
    request_context,
)
from lifeworld.authoring.schema import (
    AuthoringError,
    object_schema as obj,
    array_schema as arr,
    nullable,
    validate_schema,
    validate_value,
)
from lifeworld.core.world import World

S = {"type": "string"}
INTEGER = {"type": "integer"}


def make_world():
    world = World()
    register_canonical_systems(world)
    world.get_system("spatial").define_place(
        "place:town", "青桥", latitude=31.2, longitude=121.5
    )
    world.get_system("environment").define_area("place:town")
    return world


def port(world, *names):
    return KernelPort(
        world.kernel,
        AppPermissionProfile(
            "author-test", tuple(KernelCapabilityGrant(name) for name in names)
        ),
        "user:test",
    )


def read_step(identifier, name, payload):
    return {
        "id": identifier,
        "capability": name,
        "payload": payload,
        "resource_ref": "",
    }


def check(program, p, input_schema=None):
    validate_program(
        program,
        input_schema=input_schema or obj({}),
        configuration_schema=obj({}),
        permissions=p.permissions,
        interaction_kind="command" if program["writes"] else "query",
        view_model=tuple(program["output_schema"]["properties"]) + ("error",),
    )


def execute(program, p, world, payload=None):
    return execute_program(
        program,
        payload=payload or {},
        configuration={},
        binding={},
        clock=world.clock,
        port=p,
    )


def weather_program():
    return {
        "reads": [
            read_step("place", "spatial.place.read", {"place_id": "place:town"}),
            read_step(
                "weather",
                "weather.observation.read",
                {"area": {"$ref": "steps.place.place.place_id"}},
            ),
        ],
        "writes": [],
        "result": {
            "city": {"$ref": "steps.place.place.name"},
            "weather": {"$ref": "steps.weather.weather"},
            "observed_at": {"$ref": "steps.weather.updated_at"},
        },
        "output_schema": obj(
            {"city": S, "weather": S, "observed_at": S},
            ["city", "weather", "observed_at"],
        ),
    }


def test_information_app_composes_real_spatial_and_weather_without_private_state():
    world = make_world()
    p = port(world, "spatial.place.read", "weather.observation.read")
    program = weather_program()
    check(program, p)
    result = execute(program, p, world)
    assert result == {
        "city": "青桥",
        "weather": "clear",
        "observed_at": world.clock.iso(),
    }
    assert "severity" not in result and "area_id" not in result
    assert world.kernel.fault is None


def test_bad_fields_unpublished_operations_and_permissions_fail_before_execution():
    world = make_world()
    p = port(world, "spatial.place.read", "weather.observation.read")
    program = weather_program()
    program["reads"][1]["payload"]["area"] = {"$ref": "steps.place.place.hidden_future"}
    with pytest.raises(AuthoringError, match="unknown_reference_path"):
        check(program, p)
    program = weather_program()
    program["reads"][0]["capability"] = "kernel.admin.dump"
    with pytest.raises(AuthoringError, match="unpublished_capability"):
        check(program, p)
    with pytest.raises(AuthoringError, match="undeclared_permission"):
        check(weather_program(), port(world, "weather.observation.read"))


def test_atomic_multi_capacity_reservation_rolls_back_and_retries_once():
    world = make_world()
    capacity = world.get_system("capacity")
    capacity.add_resource("resource:staff", "organization:clinic", "staff", capacity=2)
    capacity.add_resource("resource:room", "organization:clinic", "room", capacity=1)
    p = port(world, "capacity.reserve")
    program = {
        "reads": [],
        "writes": [
            read_step(
                "staff",
                "capacity.reserve",
                {
                    "resource_id": "resource:staff",
                    "reservation_id": "visit:1",
                    "quantity": 1,
                },
            ),
            read_step(
                "room",
                "capacity.reserve",
                {
                    "resource_id": "resource:room",
                    "reservation_id": "visit:1",
                    "quantity": 2,
                },
            ),
        ],
        "result": {"reservation_id": {"$ref": "commit.reservation_id"}},
        "output_schema": obj({"reservation_id": S}, ["reservation_id"]),
    }
    check(program, p)
    rejected = execute(program, p, world)
    assert rejected["error"]
    assert capacity.available("resource:staff") == 2
    assert capacity.available("resource:room") == 1
    assert world.kernel.fault is None
    program["writes"][1]["payload"]["quantity"] = 1
    token = request_context.set("request:visit:1")
    try:
        assert execute(program, p, world) == {"reservation_id": "visit:1"}
        assert execute(program, p, world) == {"reservation_id": "visit:1"}
    finally:
        request_context.reset(token)
    assert capacity.available("resource:staff") == 1
    assert capacity.available("resource:room") == 0


def test_expression_literals_arrays_coalesce_and_missing_values_are_checked():
    target = arr(obj({"label": S, "count": INTEGER}, ["label", "count"]))
    check_binding(
        [{"label": "one", "count": 1}, {"label": "two", "count": 2}],
        target,
        {},
        path="test",
    )
    check_binding(
        [{"label": {"$ref": "input.name"}, "count": 1}],
        target,
        {"input": obj({"name": S}, ["name"])},
        path="test",
    )
    context = {"input": obj({"name": nullable(S)}, ["name"])}
    expr = {"$coalesce": [{"$ref": "input.name"}, "unknown"]}
    check_binding(expr, S, context, path="test")
    assert resolve(expr, {"input": {"name": None}}) == "unknown"
    with pytest.raises(AuthoringError, match="binding_type_mismatch"):
        check_binding(
            {"$coalesce": [{"$ref": "input.name"}, 2]}, S, context, path="test"
        )
    with pytest.raises(AuthoringError, match="binding_value_unavailable"):
        resolve({"$ref": "input.missing"}, {"input": {}})
    with pytest.raises(AuthoringError, match="invalid_expression"):
        check_binding(
            {"$eval": "arbitrary Python"}, obj({}, extra=True), {}, path="test"
        )
    with pytest.raises(AuthoringError, match="type_mismatch"):
        validate_value(True, INTEGER)
    with pytest.raises(AuthoringError, match="unknown_schema_field"):
        validate_schema({"type": "string", "python": "bad"})


def test_catalog_is_copy_isolated_and_names_actual_owners():
    world = make_world()
    rows = capabilities()
    for row in rows.values():
        owners = (
            world.kernel.registry.query_producers()
            if row.kind == "query"
            else world.kernel.registry.command_producers()
        )
        assert owners[row.capability] == row.owner
    rows["spatial.place.read"].input_schema.clear()
    assert capability("spatial.place.read").input_schema


def test_resource_grant_is_checked_against_actual_business_payload():
    from lifeworld.apps.kernel_protocol import CapabilityDenied

    world = make_world()
    capacity = world.get_system("capacity")
    capacity.add_resource("capacity:foreign", "organization:foreign", "staff", 1)
    p = KernelPort(
        world.kernel,
        AppPermissionProfile(
            "author-test",
            (KernelCapabilityGrant("capacity.reserve", ("capacity:own",)),),
        ),
        "user:test",
    )
    program = {
        "reads": [],
        "writes": [
            {
                "id": "reserve",
                "capability": "capacity.reserve",
                "resource_ref": "capacity:own",
                "payload": {
                    "resource_id": "capacity:foreign",
                    "reservation_id": "visit:1",
                },
            }
        ],
        "result": {"reservation_id": {"$ref": "commit.reservation_id"}},
        "output_schema": obj({"reservation_id": S}, ["reservation_id"]),
    }
    check(program, p)
    with pytest.raises(CapabilityDenied):
        execute(program, p, world)
    assert capacity.available("capacity:foreign") == 1


def test_two_process_instances_and_old_timer_revision_survive_restore():
    from lifeworld.kernel import CommandEnvelope

    world = make_world()
    inventory = world.get_system("inventory")
    for name in ("a", "b", "foreign"):
        inventory.define_item(
            "inventory:test:" + name,
            "product",
            10,
            available=1,
            public_listing=True,
            area="foreign" if name == "foreign" else "town",
            category="fruit",
        )
    declaration = {
        "schema_id": "lifeworld.organization-process",
        "engine_version": "lifeworld-v2.7",
        "organization_ref": "organization:market",
        "permissions": [
            {
                "capability": "inventory.restock",
                "resource_patterns": ["inventory:test:*"],
            }
        ],
        "processes": [
            {
                "process_id": "restock",
                "instance_key": {"$ref": "event.payload.entity_id"},
                "event_scope": {"area": "town"},
                "event_subscriptions": {
                    "InventoryAvailabilityPublished": {"scope": "public"}
                },
                "initial_state": "watching",
                "states": ["watching", "waiting"],
                "rules": [
                    {
                        "rule_id": "start",
                        "from_state": "watching",
                        "to_state": "waiting",
                        "trigger": {
                            "kind": "event",
                            "event_type": "InventoryAvailabilityPublished",
                            "payload_equals": {"available": False},
                        },
                        "effects": [],
                        "timers": [{"timer_id": "due", "after_seconds": 10}],
                    },
                    {
                        "rule_id": "reset",
                        "from_state": "waiting",
                        "to_state": "watching",
                        "trigger": {
                            "kind": "event",
                            "event_type": "InventoryAvailabilityPublished",
                            "payload_equals": {"available": False},
                        },
                        "effects": [],
                        "timers": [],
                    },
                    {
                        "rule_id": "restock",
                        "from_state": "waiting",
                        "to_state": "watching",
                        "trigger": {"kind": "timer", "timer_id": "due"},
                        "effects": [
                            {
                                "capability": "inventory.restock",
                                "resource_ref": {"$ref": "instance_id"},
                                "payload": {
                                    "entity_id": {"$ref": "origin.payload.entity_id"},
                                    "quantity": 6,
                                },
                            }
                        ],
                        "timers": [],
                    },
                ],
            }
        ],
    }
    host = world.get_system("organization_processes")
    host.configure([declaration])

    def command(name, payload):
        result = world.kernel.execute_batch((CommandEnvelope(name, payload),))
        assert result.ok
        world.sync()

    for name in ("a", "b", "foreign"):
        command(
            "inventory.background.consume",
            {"entity_id": "inventory:test:" + name, "quantity": 1},
        )
    assert len(host.report()["instances"]) == 2
    for _ in range(2):
        command("inventory.restock", {"entity_id": "inventory:test:a", "quantity": 1})
        command(
            "inventory.background.consume",
            {"entity_id": "inventory:test:a", "quantity": 1},
        )
    snapshot = world.snapshot()
    world.restore(snapshot)
    world.settle_until(10)
    assert inventory.get_available("inventory:test:a") == 6
    assert inventory.get_available("inventory:test:b") == 6
    assert inventory.get_available("inventory:test:foreign") == 0
    assert host.report()["rejections"] == []
    assert sum(row["restock"] for row in host.report()["rule_coverage"].values()) == 2


def test_duplicate_document_identity_cannot_overwrite_another_users_record():
    from lifeworld.kernel import CommandEnvelope

    world = make_world()
    documents = world.get_system("documents")
    documents.add("DOC-fixed", "user:other", "原始材料", "identity")
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "document.register",
                {
                    "document_id": "DOC-fixed",
                    "name": "覆盖",
                    "document_type": "identity",
                },
                actor_ref="user:test",
            ),
        )
    )
    assert not result.ok and result.error_code == "document_id_conflict"
    assert documents.documents["DOC-fixed"]["owner_ref"] == "user:other"
    assert documents.documents["DOC-fixed"]["name"] == "原始材料"


def test_private_stock_never_publishes_shop_availability_or_private_quantities():
    from lifeworld.kernel import CommandEnvelope

    world = make_world()
    inventory = world.get_system("inventory")
    for ref, listing in (("private", False), ("public", True)):
        inventory.define_item(
            ref, "product", 10, available=1, area="town", public_listing=listing
        )
        result = world.kernel.execute_batch(
            (
                CommandEnvelope(
                    "inventory.background.consume", {"entity_id": ref, "quantity": 1}
                ),
            )
        )
        assert result.ok
    facts = [
        event.payload
        for event in world.bus.log
        if event.type == "InventoryAvailabilityPublished"
    ]
    assert facts == [{"entity_id": "public", "area": "town", "available": False}]
