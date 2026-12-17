import pytest

from worldengine_sdk.roles import user_role
from lifeworld.actors.authority import ActorAuthority, ActorAuthorityContract
from lifeworld.actors.role_contracts import role_authority_contract
from lifeworld.task_package.actor_scenario_schema import validate_actor_scenario


@pytest.mark.parametrize("subject", ["reader_a", "resident:two"])
def test_generic_role_satisfies_current_runtime_contract_without_business_authority(
    subject,
):
    role = user_role(subject, ["identity", "preferences"])
    scenario = validate_actor_scenario(role["config"]["scenario"])
    authority = ActorAuthority.from_dict(
        role["config"]["authority"], actor_id=subject, label="principal"
    )
    ActorAuthorityContract.from_dict(
        role_authority_contract("principal")
    ).validate_authority(authority, actor_id=subject)
    assert not role["config"]["authority"]["capabilities"]
    assert "agent_trajectory" not in scenario["context"]["sources"]
    assert not scenario["business_actions"]
    assert role["config"]["authority"]["subject_scope"] == [subject]


def test_user_role_can_declare_async_question_policy():
    role = user_role(
        "resident",
        ["identity"],
        reply_delay_sec=30,
        reply_probability=0.75,
        expires_after_sec=600,
    )
    trigger = validate_actor_scenario(role["config"]["scenario"])["triggers"][0]

    assert trigger["delivery_delay_sec"] == 30
    assert trigger["reply_probability"] == 0.75
    assert trigger["expires_after_sec"] == 600


@pytest.mark.parametrize(
    "options",
    [
        {"persona_fields": ["financial"]},
        {"persona_fields": ["identity", "identity"]},
        {"max_turns": 0},
        {"max_turns": True},
        {"reply_delay_sec": -1},
        {"reply_probability": -0.1},
        {"reply_probability": 1.1},
        {"reply_probability": True},
        {"expires_after_sec": 0},
        {"expires_after_sec": True},
    ],
)
def test_authoring_helper_rejects_invalid_options(options):
    args = {"persona_id": "resident", "persona_fields": ["identity"], **options}
    with pytest.raises(ValueError):
        user_role(**args)
