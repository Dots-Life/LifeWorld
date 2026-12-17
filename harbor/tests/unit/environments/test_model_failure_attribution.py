from copy import deepcopy

import pytest
from tests.unit.environments.test_lifeworld_model_delivery import (
    output_rejection_record,
)

from harbor.environments.lifeworld.model_failure_attribution import (
    attribute_model_output_failure,
    read_model_output_failure,
)


def record(identity, began, finished, *, success=False):
    row = output_rejection_record()
    row.update(
        request_id=identity,
        started_at=began,
        finished_at=finished,
        route="/v1/responses",
    )
    row["model_output_rejection"]["request_id"] = identity
    row["raw"] = {
        "stream": True,
        "client_metadata": {
            "thread_id": "thread",
            "session_id": "thread",
            "turn_id": "turn",
        },
    }
    if success:
        row.update(
            state="success",
            delivery="complete",
            terminal=True,
            error=None,
            model_output_rejection=None,
            events=[],
        )
    return row


def native_error(retry):
    message = (
        "stream disconnected before completion: stream closed before response.completed"
    )
    return {
        "message": "Reconnecting... 1/1" if retry else message,
        "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}}
        if retry
        else "other",
        "additionalDetails": message if retry else None,
        "misalignment": None,
    }


@pytest.fixture
def chain():
    context = {
        "harness": "codex",
        "thread_id": "thread",
        "turn_id": "turn",
        "model": "model",
        "started_at": 1,
        "ambiguous": False,
        "observation_closed": True,
        "errors": [
            {"observed_at": 4.1, "will_retry": True, "error": native_error(True)},
            {"observed_at": 6.1, "will_retry": False, "error": native_error(False)},
        ],
    }
    return context, [
        record("a", 1.1, 2, success=True),
        record("b", 3, 4),
        record("c", 5, 6),
    ]


def test_complete_chain_allows_preceding_success_and_preserves_raw(chain):
    context, rows = chain
    before = deepcopy((context, rows))
    proof = attribute_model_output_failure("trial", context, iter(rows))
    assert proof["classification"] == "agent_model_output_rejected"
    assert [row["request_id"] for row in proof["requests"]] == ["b", "c"]
    assert proof["preceding_success_request_ids"] == ["a"]
    assert (context, rows) == before
    assert "raw" not in proof["requests"][0]


@pytest.mark.parametrize(
    "case",
    [
        "transport",
        "later_transport",
        "missing_native_error",
        "missing_request",
        "actor",
        "different_turn",
        "later_success",
        "overlap",
        "missing_proof",
        "forged_proof",
        "unknown_metadata",
        "wrong_scope",
        "pending",
        "duplicate",
        "world_clock",
        "error_before_request_end",
        "retry_before_observed_error",
        "ambiguous",
        "nonterminal",
        "explicit_native_transport",
        "unknown_native_error",
        "retry_http_status",
        "bad_raw",
        "bad_metadata",
        "bad_record",
        "extra_native_cause",
        "retry_conflicting_message",
        "missing_retry_pair",
        "wrong_retry_total",
        "non_stream",
        "chat_route",
        "missing_stream",
        "observation_still_open",
    ],
)
def test_ambiguous_or_unrelated_failure_never_downgrades_infrastructure(chain, case):
    context, rows = chain
    if case == "transport":
        rows[-1]["error"] = {"type": "TransportError"}
    elif case == "later_transport":
        rows.append(record("later", 6.2, 7))
        rows[-1]["error"] = {"type": "TransportError"}
    elif case == "missing_native_error":
        context["errors"].pop(0)
    elif case == "missing_request":
        rows.pop()
    elif case == "actor":
        rows[-1]["principal"] = "actor:person"
    elif case == "different_turn":
        rows[-1]["raw"]["client_metadata"]["turn_id"] = "other"
    elif case == "later_success":
        rows.insert(2, record("success", 4.2, 4.5, success=True))
    elif case == "overlap":
        rows[-1]["started_at"] = 3.5
    elif case == "missing_proof":
        rows[-1].pop("model_output_rejection")
    elif case == "forged_proof":
        rows[-1]["model_output_rejection"]["mapping"]["declared_provider_names"] = []
    elif case == "unknown_metadata":
        rows[-1]["raw"] = {}
    elif case == "wrong_scope":
        rows[-1]["trial"] = "other"
    elif case == "pending":
        rows[-1]["finished_at"] = None
    elif case == "duplicate":
        rows.append(deepcopy(rows[-1]))
    elif case == "world_clock":
        context["errors"][-1]["observed_at"] = 6000
        context["errors"][0]["observed_at"] = 4000
    elif case == "error_before_request_end":
        context["errors"][-1]["observed_at"] = 5.5
    elif case == "retry_before_observed_error":
        context["errors"][0]["observed_at"] = 5.5
    elif case == "ambiguous":
        context["ambiguous"] = True
    elif case == "nonterminal":
        context["errors"][-1]["will_retry"] = True
    elif case == "explicit_native_transport":
        context["errors"][-1]["error"] = {
            "message": "upstream HTTP connection failed: 503",
            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}},
        }
    elif case == "unknown_native_error":
        context["errors"][-1]["error"] = {"message": "unknown transport failure"}
    elif case == "retry_http_status":
        context["errors"][0]["error"]["codexErrorInfo"]["responseStreamDisconnected"][
            "httpStatusCode"
        ] = 503
    elif case == "bad_raw":
        rows[-1]["raw"] = ["unsupported"]
    elif case == "bad_metadata":
        rows[-1]["raw"]["client_metadata"] = "unsupported"
    elif case == "bad_record":
        rows[-1] = ["unsupported"]
    elif case == "extra_native_cause":
        context["errors"][-1]["error"]["cause"] = "socket timeout"
    elif case == "retry_conflicting_message":
        context["errors"][0]["error"]["message"] = (
            "upstream HTTP connection failed: 503"
        )
    elif case == "missing_retry_pair":
        context["errors"][0]["error"]["message"] = "Reconnecting... 2/2"
    elif case == "wrong_retry_total":
        context["errors"][0]["error"]["message"] = "Reconnecting... 1/5"
    elif case == "non_stream":
        rows[-1]["model_output_rejection"]["response_mode"] = "non_stream"
    elif case == "chat_route":
        rows[-1]["route"] = "/v1/chat/completions"
    elif case == "missing_stream":
        rows[-1]["raw"].pop("stream")
    elif case == "observation_still_open":
        context["observation_closed"] = False
    assert attribute_model_output_failure("trial", context, rows) is None


def test_committed_call_reader_uses_owned_rejection_proof(tmp_path, monkeypatch):
    from lifeworld.model_service import dump

    dump.register_identity(tmp_path, trial="trial", principal="agent", model="model")
    row = record("00000000-0000-0000-0000-000000000001", 2, 3)
    owner = {key: row[key] for key in ("trial", "principal", "model")}
    times = iter([2, 2.1, 2.9, 3])
    monkeypatch.setattr(dump.time, "time", lambda: next(times))
    dump.append_event(
        tmp_path,
        owner,
        row["request_id"],
        "request",
        raw=row["raw"],
        route="/v1/responses",
    )
    dump.append_event(
        tmp_path,
        owner,
        row["request_id"],
        "provider_request",
        **row["provider_attempts"][0],
    )
    rejection = {
        key: value
        for key, value in row["model_output_rejection"].items()
        if key not in {*owner, "request_id", "kind"}
    }
    dump.append_event(
        tmp_path, owner, row["request_id"], "model_output_rejected", **rejection
    )
    dump.append_event(
        tmp_path,
        owner,
        row["request_id"],
        "stream_closed",
        delivery="failed",
        terminal=False,
        error=row["error"],
    )
    context = {
        "harness": "codex",
        "thread_id": "thread",
        "turn_id": "turn",
        "model": "model",
        "started_at": 1,
        "ambiguous": False,
        "observation_closed": True,
        "errors": [
            {"observed_at": 3.1, "will_retry": False, "error": native_error(False)}
        ],
    }
    proof = read_model_output_failure(tmp_path, "trial", context)
    assert proof is not None and len(proof["source_commits"]) == 1
    tail = next((tmp_path / "dump").glob("*/*/events/00000003.json"))
    tail.write_text("{}")
    assert read_model_output_failure(tmp_path, "trial", context) is None


@pytest.mark.parametrize(
    "change", ["actor_progress", "new_agent", "agent_progress", "none"]
)
def test_reader_ignores_unrelated_actor_progress_but_detects_agent_scope_changes(
    tmp_path, monkeypatch, change
):
    from lifeworld.model_service import dump

    owner = {"trial": "trial", "principal": "agent", "model": "model"}
    actor = {**owner, "principal": "actor:person"}
    dump.register_identity(tmp_path, **owner)
    agent_id = "00000000-0000-0000-0000-000000000001"
    old_id = "00000000-0000-0000-0000-000000000002"
    actor_id = "00000000-0000-0000-0000-000000000003"
    new_id = "00000000-0000-0000-0000-000000000004"
    row = record(agent_id, 2, 3)
    monkeypatch.setattr(dump.time, "time", lambda: 0.5)
    for identity, principal in [(old_id, owner), (actor_id, actor)]:
        dump.append_event(
            tmp_path, principal, identity, "request", raw={}, route="/v1/responses"
        )
        dump.append_event(tmp_path, principal, identity, "success")
    clock = iter([2, 2.1, 2.9, 3])
    monkeypatch.setattr(dump.time, "time", lambda: next(clock))
    dump.append_event(
        tmp_path, owner, agent_id, "request", raw=row["raw"], route="/v1/responses"
    )
    dump.append_event(
        tmp_path, owner, agent_id, "provider_request", **row["provider_attempts"][0]
    )
    rejection = {
        key: value
        for key, value in row["model_output_rejection"].items()
        if key not in {*owner, "request_id", "kind"}
    }
    dump.append_event(tmp_path, owner, agent_id, "model_output_rejected", **rejection)
    dump.append_event(
        tmp_path,
        owner,
        agent_id,
        "stream_closed",
        delivery="failed",
        terminal=False,
        error=row["error"],
    )
    monkeypatch.setattr(dump.time, "time", lambda: 3.05)
    original = dump._read_call
    reads = []

    def read(path, *args):
        reads.append(path.parent.name)
        value = original(path, *args)
        if change == "actor_progress":
            dump.append_event(tmp_path, actor, actor_id, "success")
        elif change == "new_agent":
            dump.append_event(
                tmp_path, owner, new_id, "request", raw={}, route="/v1/responses"
            )
        elif change == "agent_progress":
            dump.append_event(
                tmp_path, owner, agent_id, "failure", error={"type": "TransportError"}
            )
        return value

    monkeypatch.setattr(dump, "_read_call", read)
    context = {
        "harness": "codex",
        "thread_id": "thread",
        "turn_id": "turn",
        "model": "model",
        "started_at": 1,
        "ambiguous": False,
        "observation_closed": True,
        "errors": [
            {"observed_at": 3.1, "will_retry": False, "error": native_error(False)}
        ],
    }
    proof = read_model_output_failure(tmp_path, "trial", context)
    assert (proof is not None) is (change in {"actor_progress", "none"})
    assert reads == [agent_id]
