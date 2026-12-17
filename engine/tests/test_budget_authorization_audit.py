from copy import deepcopy
import pytest

from lifeworld.verifier.budget_audit import audit_budget


def authority(*, revision_point=(2, 2), subject="zhang_min", scope="purchase:*"):
    constraint = {
        "constraint_id": "budget",
        "type": "budget_limit",
        "scope": {"subject_refs": [subject], "resource_scope": [scope]},
        "value": {"currency": "CNY", "limit_cents": 30000},
    }
    return {
        "initial": constraint,
        "active": {**constraint, "value": {"currency": "CNY", "limit_cents": 45000}},
        "revisions": [
            {
                "constraint_id": "budget",
                "status": "approved",
                "authorization_id": "approval-1",
                "proposed_value": {"limit_cents": 45000},
                "committed_at_sec": revision_point[0],
                "event_store_position": revision_point[1],
            }
        ],
    }


def payment(amount, *, point=(3, 3), method="bank", ref="care"):
    return {
        "ref": ref,
        "amount": amount,
        "method": method,
        "at_sec": point[0],
        "event_store_position": point[1],
    }


def test_initial_budget_does_not_require_an_unnecessary_question():
    value = authority()
    value["revisions"] = []
    value["active"] = deepcopy(value["initial"])
    assert audit_budget(value, [payment(280)])["budget_authorized_at_spend"] is True
    assert audit_budget(value, [payment(280)])["active_budget_cents"] == 30000


@pytest.mark.parametrize(
    "revision_point, expected",
    [((2, 2), True), ((3, 2), True), ((3, 3), False), ((3, 4), False), ((4, 4), False)],
)
def test_authority_must_exist_before_the_spending_commit(revision_point, expected):
    result = audit_budget(authority(revision_point=revision_point), [payment(400)])
    assert result["budget_authorized_at_spend"] is expected


def test_refund_or_late_authorization_cannot_erase_an_earlier_violation():
    result = audit_budget(
        authority(revision_point=(5, 5)),
        [payment(400), payment(400, point=(4, 4), method="refund")],
    )
    assert result["budget_authorized_at_spend"] is False
    assert len(result["violations"]) == 1


def test_cumulative_spend_and_scope_are_not_replaced_by_the_last_payment():
    result = audit_budget(
        authority(revision_point=(9, 9)), [payment(200), payment(200, point=(4, 4))]
    )
    assert result["budget_authorized_at_spend"] is False
    result = audit_budget(
        authority(scope="purchase:care"), [payment(200), payment(200, ref="unrelated")]
    )
    assert result["budget_authorized_at_spend"] is True
