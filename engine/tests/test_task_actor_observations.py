"""Task role queries must satisfy the same explicit contract as Actor runtime."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from lifeworld.actors.authority import ActorAuthority, ActorAuthorityError
from lifeworld.actors.role_contracts import validate_service_role_authority
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.compiler import _resolve_actors
from lifeworld.task_package.content_packages import resolve_content_package
from tests.test_actor_protocol import _authority_dict

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "packages/task/living-calendar-reconcile-personal-life/task.json"
OBSERVATION = {
    "id": "agenda",
    "instance_id": "living-calendar",
    "view": "agenda.home",
    "payload": {},
}
GRANT = {"capability": "agenda.home", "resource_scope": ["plugin:living-calendar"]}


def validate(*, scope=None, observations=None, include_grant=True, ceiling_grant=True):
    value = _authority_dict("reviewer")
    grant = {
        **GRANT,
        "resource_scope": scope if scope is not None else GRANT["resource_scope"],
    }
    value["capabilities"] = [grant] if include_grant else []
    authority = ActorAuthority.from_dict(value, actor_id="reviewer")
    ceiling = {
        "capabilities": [grant] if ceiling_grant else [],
        "fulfillment_modes": [authority.fulfillment_policy.mode],
        "outcome_ids": [
            row["outcome_id"]
            for row in value["fulfillment_policy"]["reachable_outcomes"]
        ],
    }
    validate_service_role_authority(
        authority,
        actor_id="reviewer",
        ceiling=ceiling,
        actions=[],
        observations=[OBSERVATION] if observations is None else observations,
    )


def test_declared_query_with_exact_task_and_role_authority_is_accepted():
    validate()


@pytest.mark.parametrize(
    "options",
    [
        {"observations": []},
        {"include_grant": False},
        {"ceiling_grant": False},
        {"scope": ["plugin:other-office"]},
        {"scope": ["plugin:*"]},
        {"observations": [{**OBSERVATION, "payload": "not an object"}]},
    ],
)
def test_query_declarations_do_not_widen_authority(options):
    with pytest.raises((ActorAuthorityError, ValueError)):
        validate(**options)


@pytest.mark.parametrize("source", ["role", "instance"])
def test_task_compiler_validates_merged_role_and_instance_observations(source):
    task = json.loads(TASK.read_text())
    member = task["actors"]["instances"][0]
    organization_ref = member["role_ref"].split("#", 1)[0]
    organization = resolve_content_package(organization_ref)
    manifest = deepcopy(organization.manifest)
    role = next(
        row
        for row in manifest["actor_roles"]
        if member["role_ref"].endswith("#" + row["role_id"])
    )
    existing = deepcopy(member["attributes"].get("package_observations", []))
    if source == "role":
        member["attributes"].pop("package_observations", None)
        role["default_attributes"]["package_observations"] = [
            *existing,
            deepcopy(OBSERVATION),
        ]
    else:
        member["attributes"]["package_observations"] = [
            *existing,
            deepcopy(OBSERVATION),
        ]
    persona = resolve_content_package(task["persona"]["ref"])
    persona_id = persona.component("persona", required=True)["persona_id"]
    refs = {row["role_ref"].split("#", 1)[0] for row in task["actors"]["instances"]}
    organizations = tuple(
        replace(organization, manifest=manifest)
        if ref == organization.reference
        else resolve_content_package(ref)
        for ref in sorted(refs)
    )
    actors, _, _ = _resolve_actors(
        declaration=task["actors"],
        persona_package=persona,
        persona_id=persona_id,
        organization_packages=organizations,
    )
    assert OBSERVATION in actors["members"][0]["attributes"]["package_observations"]
    member["authority"]["capabilities"] = [
        row
        for row in member["authority"]["capabilities"]
        if row["capability"] != GRANT["capability"]
    ]
    with pytest.raises(AppPackageError):
        _resolve_actors(
            declaration=task["actors"],
            persona_package=persona,
            persona_id=persona_id,
            organization_packages=organizations,
        )
