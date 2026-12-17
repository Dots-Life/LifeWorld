"""Published r2 visa package keeps handoff and public-time contracts intact."""

import json
from pathlib import Path

from lifeworld.gui.static_client import project_public_time

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "packages/task/visa-material-correction-shanghai-v2"
PERSONA = ROOT / "packages/persona/wang-ning/persona-wang-ning-v1.4.0-shanghai-realism"


def test_mail_delivery_is_a_required_success_item_with_user_handoff_action():
    task = json.loads((TASK / "task.json").read_text())
    evaluation = json.loads((TASK / "verifier/evaluation.json").read_text())
    principal = task["actors"]["principal"]["config"]

    assert {
        "component": "requested_work",
        "item": "mail_delivery",
    } in evaluation["aggregation"]["success_items"]
    assert evaluation["aggregation"]["normalization"]["divisor"] == 9
    assert any(
        row["outcome_id"] == "principal_action.confirm_mail_handoff"
        for row in principal["authority"]["fulfillment_policy"]["reachable_outcomes"]
    )
    assert any(
        row["id"] == "confirm_mail_handoff" and row["instance_id"] == "lucheng-postal"
        for row in principal["scenario"]["business_actions"]
    )
    assert any(
        row["instance_id"] == "lucheng-postal" and row["view"] == "commerce.home"
        for row in principal["scenario"]["package_observations"]
    )


def test_delivered_product_config_contains_no_scheduler_time_fields():
    for path in (
        ROOT / "packages/app/shenheng/1.5.0/client/assets/config.json",
        ROOT / "packages/app/daymark/1.5.0/client/assets/config.json",
        ROOT / "packages/app/parcel/1.0.0/client/assets/config.json",
    ):
        value = project_public_time(json.loads(path.read_text()))
        keys = set()

        def collect(item, found):
            if isinstance(item, dict):
                found.update(item)
                for child in item.values():
                    collect(child, found)
            elif isinstance(item, list):
                for child in item:
                    collect(child, found)

        collect(value, keys)
        assert not {"at_sec", "created_sec", "expires_sec", "due_at"} & keys


def test_persona_desktop_contains_life_products_not_explicit_instructions():
    task = json.loads((TASK / "task.json").read_text())
    assert task["persona"]["ref"].endswith("@persona-wang-ning-v1.4.0-shanghai-realism")
    names = {path.name for path in (PERSONA / "desktop-files").rglob("*")}
    assert (
        not {
            "电脑使用说明.txt",
            "家人联系方式.txt",
            "家庭成员联系方式.txt",
            "使用说明.txt",
        }
        & names
    )
