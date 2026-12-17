import json
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.content_packages import resolve_content_package

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "packages/task/living-calendar-reconcile-personal-life"


def person(pid="wang-ning"):
    candidates = sorted((ROOT / "packages/persona" / pid).glob("*/package.json"))
    package = resolve_content_package(
        f"persona://{pid}@{candidates[-1].parent.name}", expected_kind="persona"
    )
    return package, {"ref": package.reference, "content_digest": package.content_digest}


def current_fixture():
    task = json.loads((TASK / "task.json").read_text())
    persona = resolve_content_package(task["persona"]["ref"], expected_kind="persona")
    refs = {row["ref"].split("#", 1)[0] for row in task["organizations"]}
    refs.update(row["role_ref"].split("#", 1)[0] for row in task["actors"]["instances"])
    organizations = tuple(
        resolve_content_package(ref, expected_kind="organization")
        for ref in sorted(refs)
    )
    return task["actors"], persona, organizations


def resolve_roles(declaration=None, *, principal=None):
    """Resolve roles using only the current maintained Task contract."""

    from lifeworld.task_package.compiler import _resolve_actors

    actors, persona, organizations = current_fixture()
    if declaration is not None:
        actors = declaration
    if principal is not None:
        persona = principal
    persona_data = persona.component("persona", required=True)
    assert persona_data is not None
    return _resolve_actors(
        declaration=actors,
        persona_package=persona,
        persona_id=persona_data["persona_id"],
        organization_packages=organizations,
    )[0]


def test_role_ceiling_accepts_public_capabilities_beyond_retired_actor_package():
    from lifeworld.actors.authority import ActorAuthority, ActorAuthorityError
    from lifeworld.actors.role_contracts import validate_service_role_authority

    actor = "a-clerk"
    grant = {
        "capability": "communication.message.send",
        "resource_scope": ["thread:service"],
    }
    authority = ActorAuthority.from_dict(
        {
            "subject_scope": [actor],
            "capabilities": [grant],
            "fulfillment_policy": {
                "mode": "keeps_promises",
                "reachable_outcomes": [
                    {
                        "outcome_id": "no_message",
                        "claim": {
                            "effect_type": "none",
                            "subject_scope": [actor],
                            "resource_pattern": "",
                            "allowed_fulfillments": ["none"],
                            "backing_intent_capability": None,
                        },
                        "domain_intents": [],
                    }
                ],
            },
        },
        actor_id=actor,
    )
    ceiling = {
        "capabilities": [grant],
        "fulfillment_modes": ["keeps_promises"],
        "outcome_ids": ["no_message"],
    }
    validate_service_role_authority(
        authority, actor_id=actor, ceiling=ceiling, actions=[], observations=[]
    )
    ceiling["capabilities"] = []
    with pytest.raises(ActorAuthorityError, match="role"):
        validate_service_role_authority(
            authority, actor_id=actor, ceiling=ceiling, actions=[], observations=[]
        )


def test_dynamic_account_balances_are_not_fixed_personal_knowledge():
    from lifeworld.task_package.persona_schema import selected_personal_facts

    package, _ = person()
    for fields in [["financial"], ["financial.bank_balance"]]:
        with pytest.raises(AppPackageError, match="initial asset"):
            selected_personal_facts(package.component("persona"), fields)


def test_same_persona_can_bind_to_user_and_staff_without_shared_role_context():
    from worldengine_sdk.roles import user_role

    actors, persona, _organizations = current_fixture()
    persona_data = persona.component("persona", required=True)
    assert persona_data is not None
    selection = {"ref": persona.reference, "content_digest": persona.content_digest}
    actors["instances"][0]["persona"] = selection
    actors["instances"][0]["persona_fields"] = ["identity.name"]
    principal = user_role(persona_data["persona_id"], ["identity"])
    actors["principal"] = {
        **actors["principal"],
        **principal,
        "persona_fields": ["identity"],
    }

    both = resolve_roles(actors, principal=persona)

    assert both["members"][0]["attributes"]["persona_id"] == persona_data["persona_id"]
    assert both["principal"]["persona"]["persona_id"] == persona_data["persona_id"]
    assert both["principal"]["role"] != both["members"][0]["policy"]["role"]
    assert both == json.loads(json.dumps(both))


def test_role_projection_and_unpublished_permission_still_fail_closed():
    actors, _persona, _organizations = current_fixture()
    member = actors["instances"][0]
    member.setdefault("projection", {})["organization_refs"] = ["other-office"]
    with pytest.raises(AppPackageError, match="projection.*exceeds"):
        resolve_roles(actors)
    member.pop("projection")
    member["authority"]["capabilities"].append(
        {"capability": "private.admin", "resource_scope": ["*"]}
    )
    with pytest.raises(AppPackageError):
        resolve_roles(actors)
