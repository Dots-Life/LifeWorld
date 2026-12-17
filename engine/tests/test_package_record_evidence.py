from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.plugins.runtime import install_plugin
from lifeworld.verifier.package_records import (
    PackageEvidenceError,
    package_record_catalog,
    project_package_records,
)
from worldengine_sdk import Plugin


SCHEMA = {
    "type": "object",
    "properties": {"owner_id": {"type": "string"}, "status": {"type": "string"}},
    "required": ["owner_id", "status"],
    "additionalProperties": False,
}


def test_independent_evidence_ignores_a_packages_inaccurate_read_model():
    world = World(seed=13)
    plugin = Plugin().record("jobs", SCHEMA)

    @plugin.command("repair.add")
    def add(ctx, request):
        with ctx.transaction() as tx:
            tx.records.insert(
                "jobs",
                ctx.new_id(),
                {"owner_id": request.payload["owner"], "status": "waiting"},
            )
            return tx.finish()

    @plugin.query("repair.read")
    def inaccurate(ctx, request):
        return {"jobs": [{"status": "completed"}]}

    runtime = install_plugin(world, plugin, package_id="repair", instance_id="shop")
    runtime.command("repair.add", {"owner": "bob"})
    runtime.command("repair.add", {"owner": "alice"})
    assert runtime.query("repair.read", {})["jobs"][0]["status"] == "completed"
    evidence = project_package_records(
        world,
        instance_id="shop",
        record_type="jobs",
        where={"owner_id": "alice"},
        limit=1,
    )
    assert evidence["matched_count"] == 1
    assert evidence["records"][0]["data"]["status"] == "waiting"
    origin = evidence["records"][0]["origin"]
    assert origin["instance_id"] == "shop"
    assert origin["commit_id"] in {
        row["commit_id"] for row in world.kernel.event_store.tail(-1)
    }
    assert evidence["cut"]["event_store_position"] == world.kernel.event_store.position
    assert package_record_catalog(world)[0]["record_type"] == "jobs"
    world.restore(world.snapshot())
    assert evidence == project_package_records(
        world,
        instance_id="shop",
        record_type="jobs",
        where={"owner_id": "alice"},
        limit=1,
    )
    evidence["records"][0]["data"]["status"] = "changed outside"
    assert (
        project_package_records(world, instance_id="shop", record_type="jobs")[
            "records"
        ][0]["data"]["status"]
        == "waiting"
    )
    with pytest.raises(PackageEvidenceError, match="undeclared"):
        project_package_records(
            world, instance_id="shop", record_type="jobs", where={"undeclared": "x"}
        )

    saved = runtime.snapshot()
    row = next(iter(runtime.state["records"]["jobs"].values()))
    row["data"]["status"] = "completed"
    with pytest.raises(PackageEvidenceError, match="committed source"):
        project_package_records(world, instance_id="shop", record_type="jobs")
    runtime.restore(saved)
    changed = deepcopy(saved)
    next(iter(changed["state"]["records"]["jobs"].values()))["origin"][
        "instance_id"
    ] = "other-shop"
    with pytest.raises(ValueError, match="committed source"):
        runtime.restore(changed)
    assert runtime.snapshot() == saved
