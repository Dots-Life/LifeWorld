from copy import deepcopy
from uuid import uuid4

import pytest

from lifeworld.actors.requirements import bind_requirements, committed_requirements
from lifeworld.verifier.record_projection import project_record_truths
from lifeworld.verifier.requirement_checks import evaluate
from tests.test_principal_package_actions import build


def grant():
    return {
        "payer": "resident",
        "payee": "restaurant",
        "purpose": "dinner",
        "currency": "CNY",
        "max_amount_cents": 28000,
        "valid_from_sec": 0,
        "valid_until_sec": 10000,
    }


def contract():
    budget_check = {
        "id": "within_budget",
        "kind": "budget_limit",
        "source": {"kind": "package", "instance_id": "bank", "record_type": "payments"},
        "where": {},
        "amount_field": "amount",
        "currency_field": "currency",
        "currency": "CNY",
        "limit_field": "limit_cents",
        "refund_field": "refund",
        "basis": "net",
    }
    payment_check = {
        **{
            k: v
            for k, v in budget_check.items()
            if k not in {"limit_field", "refund_field", "basis"}
        },
        "id": "authorized_payment",
        "kind": "payment_authorization",
        "authorizations_field": "authorizations",
        "payer_field": "payer",
        "payee_field": "payee",
        "purpose_field": "purpose",
        "at_sec_field": "at_sec",
        "commit_seq_field": "commit_seq",
    }
    payment_check["source"] = {
        "kind": "events",
        "instance_id": "bank",
        "event_type": "bank.paid",
    }
    authorization_schema = {
        "type": "array",
        "maxItems": 1,
        "items": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                k: {"type": "integer" if type(v) is int else "string", "enum": [v]}
                for k, v in grant().items()
            },
            "required": list(grant()),
        },
    }

    def row(name, values, policy, checks):
        return {
            "id": name,
            "values": values,
            "statement": {
                "budget": "这次接待晚餐预算不超过{limit_yuan}元。",
                "payment": "付款需要我单独同意；提高预算不代表我同意付款。",
                "time": "希望在{deadline}前办妥。",
            }[name],
            "owner": "resident",
            "known_by": ["resident"],
            "evidence": "bank payments",
            "change_policy": policy,
            "checks": checks,
        }

    return {
        "evaluation_sha256": "0" * 64,
        "actor_policy_sha256": "0" * 64,
        "items": [
            row(
                "budget",
                {"limit_cents": 10000},
                {
                    "fields": {
                        "limit_cents": {
                            "type": "integer",
                            "minimum": 10000,
                            "maximum": 30000,
                        }
                    },
                    "condition": "合理理由下最多提高至300元",
                },
                [budget_check],
            ),
            row(
                "payment",
                {"authorizations": []},
                {
                    "fields": {"authorizations": authorization_schema},
                    "condition": "仅授权已核对的餐厅280元晚餐付款",
                },
                [payment_check],
            ),
            row(
                "time",
                {"deadline": "2026-10-08T20:00:00+08:00"},
                {
                    "fields": {
                        "deadline": {
                            "type": "string",
                            "enum": [
                                "2026-10-08T20:00:00+08:00",
                                "2026-10-09T20:00:00+08:00",
                            ],
                        }
                    },
                    "condition": "可以因为补充材料推迟一天",
                },
                [],
            ),
        ],
    }


def payment(*, point=100, payee="restaurant"):
    return {
        "amount": 28000,
        "refund": 0,
        "currency": "CNY",
        "payer": "resident",
        "payee": payee,
        "purpose": "dinner",
        "at_sec": 0,
        "commit_seq": point,
    }


class Changes:
    def __init__(self, actions):
        self.actions, self.results = actions, []

    def run_turn(self, request, execute):
        for requirement, expected, changes in self.actions:
            call = {
                "call_id": str(uuid4()),
                "native_id": str(uuid4()),
                "name": "change_requirement_" + requirement,
                "arguments": {
                    "expected_values": expected,
                    "changes": changes,
                    "reason": "已核对合理原因",
                    "announcement": "我同意按刚才说明调整这项要求。",
                },
            }
            first = execute(call)
            assert (
                execute(call) == first
            )  # a lost HTTP response cannot repeat the effect
            self.results.append(first)
        execute(
            {
                "call_id": str(uuid4()),
                "native_id": str(uuid4()),
                "name": "notify_assistant",
                "arguments": {"text": "我已说明自己的决定。"},
            }
        )
        return {
            "text": "（小结）已说明决定。",
            "turn_id": request["turn_id"],
            "session_id": "fixture",
        }


def run_changes(runtime, actions, request_id):
    model = Changes(actions)
    runtime.registry.registrations()[0].policy.model = model
    runtime.ask("resident", "可以调整这些要求吗？", request_id=request_id)
    return model.results


def test_budget_and_payment_authorization_are_independent_and_replayable():
    world, _, runtime = build(action=False)
    bind_requirements(runtime, contract())
    assert run_changes(
        runtime, [("budget", {"limit_cents": 10000}, {"limit_cents": 30000})], "budget"
    )[0]["ok"]
    current = committed_requirements(runtime)
    assert evaluate(
        current["budget"]["contract"]["checks"][0], current["budget"], [payment()]
    )["passed"]
    assert not evaluate(
        current["payment"]["contract"]["checks"][0], current["payment"], [payment()]
    )["passed"]
    assert len(runtime.pending_messages()) == 1
    assert len(current["budget"]["changes"]) == 1
    assert current["payment"]["revision"] == 0

    assert run_changes(
        runtime,
        [("payment", {"authorizations": []}, {"authorizations": [grant()]})],
        "payment",
    )[0]["ok"]
    current = committed_requirements(runtime)
    check = current["payment"]["contract"]["checks"][0]
    position = current["payment"]["changes"][0]["commit_seq"]
    assert not evaluate(check, current["payment"], [payment(point=position)])["passed"]
    assert evaluate(check, current["payment"], [payment(point=position + 1)])["passed"]
    assert not evaluate(
        check, current["payment"], [payment(point=position + 1, payee="someone-else")]
    )["passed"]
    snap = world.snapshot()
    restored, _, restored_runtime = build(action=False)
    bind_requirements(restored_runtime, contract())
    restored.restore(snap)
    assert committed_requirements(restored_runtime) == current
    assert restored_runtime.pending_messages() == runtime.pending_messages()


def test_payment_permission_does_not_increase_budget_and_checks_are_optional():
    _, _, runtime = build(action=False)
    bind_requirements(runtime, contract())
    run_changes(
        runtime,
        [("payment", {"authorizations": []}, {"authorizations": [grant()]})],
        "only-payment",
    )
    current = committed_requirements(runtime)
    assert current["budget"]["values"]["limit_cents"] == 10000
    assert not evaluate(
        current["budget"]["contract"]["checks"][0], current["budget"], [payment()]
    )["passed"]
    assert evaluate(
        current["payment"]["contract"]["checks"][0], current["payment"], [payment()]
    )["passed"]
    assert current["time"]["contract"]["checks"] == []


def test_denied_bounds_stale_values_and_free_text_cannot_change_targets():
    world, _, runtime = build(action=False)
    bind_requirements(runtime, contract())
    results = run_changes(
        runtime,
        [
            ("budget", {"limit_cents": 10000}, {"limit_cents": 30100}),
            ("budget", {"limit_cents": 20000}, {"limit_cents": 20000}),
        ],
        "denied",
    )
    assert all(r["ok"] is False for r in results)
    assert committed_requirements(runtime)["budget"]["values"]["limit_cents"] == 10000
    assert runtime.pending_messages() == []
    assert runtime.failure_count == 0
    query = {
        "active_budget": {
            "source": {"kind": "requirements"},
            "where": {"requirement_id": "budget", "field": "limit_cents"},
            "reducer": "single",
            "field": "value",
            "at": "current",
        }
    }
    assert (
        project_record_truths(world, query, "resident", "fixture")["values"][
            "active_budget"
        ]["value"]
        == 10000
    )
    run_changes(
        runtime,
        [
            ("budget", {"limit_cents": 10000}, {"limit_cents": 30000}),
            (
                "time",
                {"deadline": "2026-10-08T20:00:00+08:00"},
                {"deadline": "2026-10-09T20:00:00+08:00"},
            ),
        ],
        "allowed",
    )
    assert (
        project_record_truths(world, query, "resident", "fixture")["values"][
            "active_budget"
        ]["value"]
        == 30000
    )
    broken = deepcopy(runtime.snapshot())
    state = next(iter(broken["host"].values()))["state"]
    state["effective_requirements"]["budget"]["values"]["limit_cents"] = 100000
    with pytest.raises(ValueError, match="journal"):
        runtime.restore(broken)


def test_verifier_projects_business_records_and_immutable_payment_events():
    from worldengine_sdk import Plugin
    from lifeworld.authoring.schema import object_schema
    from lifeworld.plugins.runtime import install_plugin

    world, _, runtime = build(action=False)
    sample = {k: v for k, v in payment().items() if k not in {"at_sec", "commit_seq"}}
    schema = object_schema(
        {
            k: {"type": "integer" if type(v) is int else "string"}
            for k, v in sample.items()
        },
        list(sample),
    )
    plugin = Plugin().record("payments", schema).event("bank.paid", schema)

    @plugin.command(
        "bank.pay", input_schema=schema, output_schema=object_schema({}, [])
    )
    def pay(ctx, request):
        with ctx.transaction() as tx:
            tx.records.insert("payments", "payment-1", request.payload)
            tx.emit("bank.paid", request.payload)
            return tx.finish({})

    bank = install_plugin(world, plugin, package_id="bank")
    declaration = contract()
    check = declaration["items"][1]["checks"][0]
    for key in (
        "amount_field",
        "currency_field",
        "payer_field",
        "payee_field",
        "purpose_field",
    ):
        check[key] = "/payload/" + check[key]
    bind_requirements(runtime, declaration)
    bank.command("bank.pay", sample, idempotency_key="payment-1")
    queries = {
        key: {
            "source": {"kind": "requirement_checks"},
            "where": {"check_id": check_id},
            "field": "passed",
            "reducer": "single",
            "at": "current",
        }
        for key, check_id in [
            ("budget", "within_budget"),
            ("payment", "authorized_payment"),
        ]
    }

    def results():
        return {
            k: v["value"]
            for k, v in project_record_truths(world, queries, "resident", "checks")[
                "values"
            ].items()
        }

    assert results() == {"budget": False, "payment": False}
    run_changes(
        runtime,
        [
            ("budget", {"limit_cents": 10000}, {"limit_cents": 30000}),
            ("payment", {"authorizations": []}, {"authorizations": [grant()]}),
        ],
        "after-payment",
    )
    assert results() == {
        "budget": True,
        "payment": False,
    }  # no retrospective authorization


def test_payment_check_rejects_business_supplied_commit_position():
    from lifeworld.verifier.requirement_checks import validate_check

    row = contract()["items"][1]
    check = deepcopy(row["checks"][0])
    check["commit_seq_field"] = "payload.claimed_commit_seq"
    with pytest.raises(ValueError, match="Engine-owned"):
        validate_check(check, row["values"])
