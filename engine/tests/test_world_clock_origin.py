"""A package parameter declared as the World clock origin must match the World.

Regression for the World5 Office failure (doc/v3.2/long_opening_business_clock_consistency.md):
the content set its clock origin to the Agent handoff time while a multi-year
opening made the World clock count from opening.starts_at, so business dates
ran ~4 years ahead and a valid future share expiry was rejected as past.
"""

import json

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.authoring.schema import AuthoringError, validate_schema
from lifeworld.composition.templates import expand_instances
from lifeworld.task_package.compiler import check_clock_origins
from tests.test_instance_templates import registry as registry_fixture, write

registry = registry_fixture
OPENING_START = "2023-01-08T09:00:00+08:00"
HANDOFF = "2026-11-01T08:00:00+08:00"


def _declare_clock(registry):
    data = json.loads((registry / "templates.json").read_text())
    params = data["templates"]["standard"]["parameters"]
    params["properties"]["epoch_iso"] = {"type": "string", "clock_basis": "world_origin"}
    params["required"].append("epoch_iso")
    write(registry / "templates.json", data)


def _instances(epoch_iso):
    packages, _ = expand_instances([dict(
        ref="organization://workshop@0.1.0", instance_id="east", template="standard",
        parameters={"name": "东街店", "epoch_iso": epoch_iso}, bindings={})])
    return packages


def test_declared_origin_is_recorded_and_accepted_when_it_matches(registry):
    _declare_clock(registry)
    packages = _instances(OPENING_START)
    assert packages[-1].clock_origins == {"epoch_iso": OPENING_START}
    check_clock_origins(packages, opening_starts_at=OPENING_START, world_epoch=HANDOFF)
    # Without an opening the World clock counts from world.epoch.
    check_clock_origins(_instances(HANDOFF), opening_starts_at=None, world_epoch=HANDOFF)
    # The same instant written in another timezone is the same origin.
    check_clock_origins(_instances("2023-01-08T01:00:00+00:00"),
                        opening_starts_at=OPENING_START, world_epoch=HANDOFF)


def test_handoff_time_as_origin_of_an_opening_is_rejected_with_a_hint(registry):
    _declare_clock(registry)
    with pytest.raises(AppPackageError) as failure:
        check_clock_origins(_instances(HANDOFF), opening_starts_at=OPENING_START, world_epoch=HANDOFF)
    message = str(failure.value)
    for text in ("organization://workshop@0.1.0", "instance east", "epoch_iso", OPENING_START,
                 "opening.starts_at", "Agent handoff time"):
        assert text in message


def test_other_mismatches_and_naive_times_are_rejected(registry):
    _declare_clock(registry)
    with pytest.raises(AppPackageError, match="must equal the World clock origin"):
        check_clock_origins(_instances(OPENING_START), opening_starts_at=None, world_epoch=HANDOFF)
    with pytest.raises(AppPackageError, match="timezone-aware"):
        check_clock_origins(_instances("2023-01-08T09:00:00"), opening_starts_at=OPENING_START,
                            world_epoch=HANDOFF)


def test_undeclared_parameters_are_not_guessed_from_their_name(registry):
    data = json.loads((registry / "templates.json").read_text())
    params = data["templates"]["standard"]["parameters"]
    params["properties"]["epoch_iso"] = {"type": "string"}  # no clock_basis
    write(registry / "templates.json", data)
    packages = _instances(HANDOFF)
    assert packages[-1].clock_origins == {}
    check_clock_origins(packages, opening_starts_at=OPENING_START, world_epoch=HANDOFF)


@pytest.mark.parametrize("field", [
    {"type": "string", "clock_basis": "handoff"},
    {"type": "integer", "clock_basis": "world_origin"},
])
def test_clock_basis_is_only_world_origin_on_strings(field):
    with pytest.raises(AuthoringError, match="clock_basis"):
        validate_schema({"type": "object", "properties": {"t": field}, "additionalProperties": False})
