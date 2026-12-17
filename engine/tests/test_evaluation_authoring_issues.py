from lifeworld.task_package.authoring_quality import evaluation_issues


def _evaluation(record_type):
    return {
        "artifacts": [],
        "truths": [
            {
                "id": "reply",
                "record": {
                    "source": {"kind": "package", "instance_id": "chat", "record_type": record_type},
                    "where": {"sender_id": "tech"},
                    "reducer": "count",
                    "field": "",
                    "at": "current",
                },
            }
        ],
        "components": [
            {
                "id": "assessment",
                "items": [
                    {
                        "id": "asked",
                        "method": "binary",
                        "condition": {"op": "gte", "args": [{"truth": "reply"}, {"literal": 1}]},
                    }
                ],
            }
        ],
    }


def test_single_channel_gate_without_requested_channel_is_flagged():
    issues = evaluation_issues("参数拿不准就问技术客服，先别下单。", _evaluation("call_utterances"))
    assert [issue.code for issue in issues] == ["unrequested_channel"]


def test_requested_channel_and_neutral_records_pass():
    assert not evaluation_issues("给技术客服打个电话问清楚。", _evaluation("call_utterances"))
    assert not evaluation_issues("问问技术客服。", _evaluation("messages"))


def test_alternative_channel_does_not_require_phone_request():
    evaluation = _evaluation("call_utterances")
    item = evaluation["components"][0]["items"][0]
    item["condition"] = {
        "op": "or",
        "args": [
            {"truth": "reply"},
            {"truth": "written_reply"},
        ],
    }
    evaluation["truths"].append(
        {
            "id": "written_reply",
            "record": {
                "source": {
                    "kind": "package",
                    "instance_id": "chat",
                    "record_type": "messages",
                },
                "where": {"sender_id": "tech"},
                "reducer": "count",
                "field": "",
                "at": "current",
            },
        }
    )
    assert not evaluation_issues("问问技术客服。", evaluation)


def test_fixed_absent_deliverable_without_candidates_is_flagged():
    evaluation = _evaluation("messages")
    evaluation["artifacts"] = [
        {"id": "delivery", "target": {"root": "documents", "path": "a.md"}, "format": "text", "initial_state": "absent"}
    ]
    assert [issue.code for issue in evaluation_issues("整理一下。", evaluation)] == ["fixed_delivery_path"]
