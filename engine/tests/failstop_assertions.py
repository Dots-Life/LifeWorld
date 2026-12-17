"""Assertions for invalid Worlds whose partially executed state is diagnostic only."""

import pytest
from lifeworld.kernel import WorldFaultedError
from lifeworld.verifier.package_records import package_record_catalog


def assert_failed_world(world, message=""):
    assert world.kernel.faulted
    incident = world.kernel.incidents.latest
    assert incident and incident["traceback"]
    assert message.lower() in (incident["message"] + incident["traceback"]).lower()
    with pytest.raises(WorldFaultedError):
        world.snapshot()
    with pytest.raises(WorldFaultedError):
        world.sync()
    with pytest.raises(WorldFaultedError):
        package_record_catalog(world)
    with pytest.raises(WorldFaultedError):
        world.restore({})
