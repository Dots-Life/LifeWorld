"""I-18: the user's own follow-ups, offline transactions and delegated sign-in."""

from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from lifeworld.actors import ActorRuntime
from lifeworld.actors.followups import CANCEL_TOOL, SCHEDULE_TOOL
from lifeworld.actors.harness_policy import PRINCIPAL_RULES, SYSTEM
from lifeworld.actors.quiescence import assess
from lifeworld.actors.reply import NO_REPLY_MARKER, REPLY_TOOL, platform_wording
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world import World
from lifeworld.personal_devices.offline import verify_attestation
from lifeworld.personal_devices.service import PersonalDevices
from lifeworld.plugins.runtime import install_plugin
from tests.test_principal_package_actions import build
from tests.test_quiescence import cut, kinds
from worldengine_sdk import Plugin, PluginError
from worldengine_sdk.roles import user_role


def tool_call(execute, name, arguments):
    return execute(
        {
            "call_id": str(uuid4()),
            "native_id": str(uuid4()),
            "name": name,
            "arguments": arguments,
        }
    )


PRIVATE_SUMMARY = "（私有小结）这一轮的情况我心里有数了。"


class Script:
    """Scripted user simulator: one callable per turn, in order.

    A turn returns ``(said, results)``. ``said`` is what the user says to the
    assistant and is sent through the single reply tool (I-18); an empty
    string or the old silence marker sends nothing. The native final text is
    always ``PRIVATE_SUMMARY`` and must never reach the agent.
    """

    def __init__(self, runtime, monkeypatch, turns):
        self.turns, self.requests, self.results = list(turns), [], []
        monkeypatch.setattr(runtime.model, "run_turn", self)

    def __call__(self, request, execute):
        self.requests.append(request)
        turn = self.turns.pop(0)
        said, results = turn(request, lambda n, a: tool_call(execute, n, a))
        if said and said != NO_REPLY_MARKER:
            results = [
                *results,
                tool_call(execute, REPLY_TOOL, {"text": said}),
            ]
        self.results.append(results)
        return {
            "text": PRIVATE_SUMMARY,
            "turn_id": request["turn_id"],
            "session_id": "s",
        }


def schedule(after, note, *, notify=True):
    def turn(request, call):
        result = call(
            SCHEDULE_TOOL,
            {"after_sec": after, "note": note, "intends_to_notify": notify},
        )
        return "好，我下午去趟银行，办完跟你说。", [result]

    return turn


def principal(runtime):
    return runtime.registry.registrations()[0]


def advance(world, seconds):
    WorldRuntimeCoordinator(world).advance_by(seconds)


# ---------------------------------------------------------------- registration


def test_followup_registers_privately_and_survives_restore(monkeypatch):
    world, _, runtime = build(action=False)
    script = Script(runtime, monkeypatch, [schedule(3600, "去银行办转账，办完告诉助理")])
    reply = runtime.ask("resident", "需要你去柜台办一下。", request_id="r1")
    assert reply["reply"] == "好，我下午去趟银行，办完跟你说。"
    assert script.results[0][0]["ok"] is True
    registration = principal(runtime)
    rows = registration.state["self_followups"]
    assert [r["at_sec"] for r in rows] == [3600]
    assert rows[0]["note"] == "去银行办转账，办完告诉助理"
    assert registration.wake_at_sec == 3600
    assert runtime.next_wakeup_sec(world.clock.seconds()) == 3600
    # The private note never enters the agent-facing outbox or reply.
    assert "去银行办转账" not in json.dumps(runtime.message_outbox, ensure_ascii=False)
    # Tool definitions are offered to the principal only.
    names = {t["name"] for t in script.requests[0]["tools"]}
    assert {SCHEDULE_TOOL, CANCEL_TOOL} <= names
    saved = world.snapshot()
    other, _, restored = build(action=False)
    other.restore(saved)
    item = principal(restored)
    assert item.state["self_followups"] == rows
    assert item.wake_at_sec == 3600
    assert restored.next_wakeup_sec(other.clock.seconds()) == 3600


def test_followup_after_world_deadline_is_refused_with_reason(monkeypatch):
    world, _, runtime = build(action=False)
    runtime.world_deadline_sec = 1800
    script = Script(runtime, monkeypatch, [schedule(3600, "晚于截止")])
    runtime.ask("resident", "你什么时候能办？", request_id="late")
    result = script.results[0][0]
    assert result["ok"] is False and "截止" in result["message"]
    assert not principal(runtime).state.get("self_followups")
    assert principal(runtime).wake_at_sec is None


def test_cancel_own_followup(monkeypatch):
    world, _, runtime = build(action=False)

    def cancel(request, call):
        return "不用了，已经办好了。", [call(CANCEL_TOOL, {"followup_id": "followup-1"})]

    script = Script(runtime, monkeypatch, [schedule(600, "x"), cancel])
    runtime.ask("resident", "a", request_id="a")
    runtime.ask("resident", "b", request_id="b")
    assert script.results[1][0]["ok"] is True
    state = principal(runtime).state
    assert state["self_followups"] == []
    assert state["cancelled_self_followups"][0]["followup_id"] == "followup-1"
    assert principal(runtime).wake_at_sec is None


# ------------------------------------------------------------------- wake-ups


def test_fast_forward_wakes_exactly_at_followup_with_note_and_news(monkeypatch):
    world, _, runtime = build(action=False)
    woke = []

    def wake(request, call):
        woke.append((world.clock.seconds(), json.loads(request["input"])))
        sent = call("notify_assistant", {"text": "银行那边办好了，转账已经提交。"})
        return "", [sent]

    Script(runtime, monkeypatch, [schedule(3600, "去银行办转账"), wake])
    runtime.ask("resident", "需要你去柜台办一下。", request_id="r1")
    assert world.next_event_sec() == 3600
    advance(world, 3599)
    assert woke == []
    advance(world, 1)
    assert [at for at, _ in woke] == [3600]
    context = woke[0][1]
    due = context["到期的自我跟进（私人备忘，助理看不到）"]
    assert due[0]["note"] == "去银行办转账"
    assert context["跟进登记后助理发来的消息"][0]["message"] == "需要你去柜台办一下。"
    assert context["context"]["current_trigger"]["type"] == "ActorPolicyTimer"
    state = principal(runtime).state
    assert state["self_followups"] == []
    assert state["fired_self_followups"][0]["fired_at_sec"] == 3600
    assert [m["text"] for m in runtime.pending_messages()] == [
        "银行那边办好了，转账已经提交。"
    ]


def test_wake_may_reschedule_and_stay_silent(monkeypatch):
    world, _, runtime = build(action=False)

    def again(request, call):
        return "", [call(SCHEDULE_TOOL, {"after_sec": 1800, "note": "还在排队"})]

    def finish(request, call):
        return "", []

    Script(runtime, monkeypatch, [schedule(600, "去银行"), again, finish])
    runtime.ask("resident", "x", request_id="x")
    advance(world, 600)
    state = principal(runtime).state
    assert [r["at_sec"] for r in state["self_followups"]] == [2400]
    assert runtime.next_wakeup_sec(world.clock.seconds()) == 2400
    advance(world, 1800)
    assert principal(runtime).state["self_followups"] == []
    assert runtime.pending_messages() == []


def test_agent_message_during_pending_followup_is_a_normal_wake(monkeypatch):
    world, _, runtime = build(action=False)
    seen = []

    def answer(request, call):
        seen.append(json.loads(request["input"]))
        return "我还在银行排队，办好再说。", []

    Script(runtime, monkeypatch, [schedule(3600, "去银行办转账"), answer])
    runtime.ask("resident", "需要你去柜台办一下。", request_id="r1")
    advance(world, 100)
    reply = runtime.ask("resident", "办得怎么样了？", request_id="r2")
    assert reply["reply"] == "我还在银行排队，办好再说。"
    context = seen[0]
    pending = context["尚未到期的自我跟进（私人备忘，助理看不到）"]
    assert pending[0]["note"] == "去银行办转账"
    assert context["context"]["current_trigger"]["type"] == "UserMessageDelivered"
    # The follow-up is untouched and still owns the timer.
    assert principal(runtime).wake_at_sec == 3600


# ----------------------------------------------------------- I-17 condition 3


def test_pending_followup_blocks_condition_three_until_it_fires(monkeypatch):
    world, _, runtime = build(action=False)

    def finish(request, call):
        return "", [call("notify_assistant", {"text": "银行办好了。"})]

    Script(runtime, monkeypatch, [schedule(3600, "去银行"), finish])
    runtime.ask("resident", "x", request_id="x")
    result = assess(cut(world), deadline_sec=86_400)
    assert kinds(result) == ["self_followup_pending"]
    assert result["blockers"][0]["due_at_sec"] == 3600
    # A follow-up due after the deadline cannot fire before settlement.
    assert assess(cut(world), deadline_sec=3599)["quiescent"] is True
    advance(world, 3600)
    assert kinds(assess(cut(world), deadline_sec=86_400)) == ["outbox_undelivered"]
    message = runtime.pending_messages()[0]
    runtime.accept_user_message(
        message["message_id"],
        {"session_id": "s", "native_message_id": "n", "status": "native_accepted"},
    )
    assert assess(cut(world), deadline_sec=86_400)["quiescent"] is True


def test_r200_misjudgement_promise_with_followup_is_not_settled(monkeypatch):
    """R200 r207-q: "完成后跟你说" must keep the session open until it is kept."""
    world, _, runtime = build(action=False)

    def promise(request, call):
        done = call(
            SCHEDULE_TOOL,
            {
                "after_sec": 300,
                "note": "去验证页做拼图，登录好后告诉助理“已登录”",
                "intends_to_notify": True,
            },
        )
        return "我这就去验证页做拼图，完成后跟你说。", [done]

    def keep(request, call):
        return "", [call("notify_assistant", {"text": "已登录，你继续吧。"})]

    Script(runtime, monkeypatch, [promise, keep])
    receipt = runtime.ask(
        "resident",
        "请你在浏览器里完成登录验证，好了告诉我。",
        request_id="phase:login",
        allow_no_reply=True,
        classify=True,
    )
    # The structured outcome says the user will speak again; no text parsing.
    assert receipt["outcome"] == "deferred"
    assert receipt["reply"] == "我这就去验证页做拼图，完成后跟你说。"
    assert assess(cut(world), deadline_sec=86_400)["quiescent"] is False
    advance(world, 300)
    messages = runtime.pending_messages()
    assert [m["text"] for m in messages] == ["已登录，你继续吧。"]
    assert kinds(assess(cut(world), deadline_sec=86_400)) == ["outbox_undelivered"]


def test_silent_turn_with_followup_is_deferred_not_no_reply(monkeypatch):
    _, _, runtime = build(action=False)

    def silent(request, call):
        return NO_REPLY_MARKER, [call(SCHEDULE_TOOL, {"after_sec": 60, "note": "x"})]

    Script(runtime, monkeypatch, [silent])
    receipt = runtime.ask(
        "resident", "第一阶段好了。", request_id="p", allow_no_reply=True, classify=True
    )
    assert receipt == {"reply": "", "asked_count": 1, "outcome": "deferred"}


# --------------------------------------------------------------- prompt rules


def test_system_prompt_states_rules_openly_for_the_principal_only(monkeypatch):
    world, _, runtime = build(action=False)
    script = Script(runtime, monkeypatch, [lambda r, c: ("好的。", [])])
    runtime.ask("resident", "x", request_id="x")
    system = script.requests[0]["system"]
    assert PRINCIPAL_RULES in system
    for phrase in ("保持静默", "给自己定跟进", "线下", "不提平台"):
        assert phrase in system
    assert PRINCIPAL_RULES not in SYSTEM


@pytest.mark.parametrize(
    "text",
    [
        "我已经登记了跟进时间，一小时后提醒我。",
        "我会用特权工具登录。",
        NO_REPLY_MARKER,
        "我调用 schedule_own_followup 了",
        "这只是评测助理的一个环节。",
    ],
)
def test_platform_wording_is_detected(text):
    assert platform_wording(text)


@pytest.mark.parametrize(
    "text",
    [
        "我下午去趟银行，办好跟你说。",
        "我已经在电脑上登录好了，你再试试。",
        "验证码是 384921。",
        "好的，谢谢，先这样。",
    ],
)
def test_natural_user_wording_passes(text):
    assert platform_wording(text) == []


# --------------------------------------------- single outlet (I-18 unified)


def test_platform_wording_is_refused_and_restated_within_the_same_turn(
    monkeypatch,
):
    world, _, runtime = build(action=False)

    def leak_then_restate(request, call):
        refused = call("notify_assistant", {"text": "我设了定时唤醒，等会儿再说"})
        restated = call("notify_assistant", {"text": "我等会儿再跟你说。"})
        return "", [refused, restated]

    script = Script(runtime, monkeypatch, [leak_then_restate])
    receipt = runtime.ask("resident", "x", request_id="x")
    refused, restated = script.results[0]
    assert refused["ok"] is False and refused["code"] == "platform_wording"
    assert "请用你自己的话重新说一遍" in refused["message"]
    assert "定时唤醒" in refused["message"]
    assert restated["ok"] is True
    # Only the restated words reach the agent; no flag-only path remains.
    assert receipt["reply"] == "我等会儿再跟你说。"
    assert all("platform_wording" not in row["audit"] for row in runtime.interactions)


def test_final_text_never_reaches_the_agent_in_any_wake(monkeypatch):
    world, _, runtime = build(action=False)

    def question(request, call):
        return "我周六有空。", []

    def proactive(request, call):
        return "", []  # a follow-up wake that decides to say nothing

    Script(
        runtime,
        monkeypatch,
        [schedule(600, "看看要不要补充"), question, proactive],
    )
    runtime.ask("resident", "需要你去柜台办一下。", request_id="r0")
    reply = runtime.ask("resident", "周末哪天有空？", request_id="r1")
    assert reply["reply"] == "我周六有空。"
    phase = runtime.ask(
        "resident", "办好了", request_id="p", allow_no_reply=True, classify=True
    )
    # No tool message: silent, whatever the private final text says.
    assert phase == {"reply": "", "asked_count": 3, "outcome": "no_reply"}
    advance(world, 600)
    surfaces = json.dumps(
        [runtime.message_outbox, runtime.dialogue_receipts, runtime.questions],
        ensure_ascii=False,
    )
    assert PRIVATE_SUMMARY not in surfaces
    assert all(
        row["human_message"]["body"] != PRIVATE_SUMMARY for row in runtime.interactions
    )


def test_several_messages_in_one_turn_become_one_reply_in_call_order(monkeypatch):
    _, _, runtime = build(action=False)

    def two(request, call):
        return "", [
            call("notify_assistant", {"text": "好的，收到。", "acknowledgement_only": True}),
            call("notify_assistant", {"text": "另外，返程也帮我订一下。"}),
        ]

    Script(runtime, monkeypatch, [two])
    receipt = runtime.ask(
        "resident", "去程订好了。", request_id="p", allow_no_reply=True, classify=True
    )
    assert receipt == {
        "reply": "好的，收到。\n\n另外，返程也帮我订一下。",
        "asked_count": 1,
        "outcome": "continue",
    }
    # Held messages are delivered once, through the receipt, never the outbox.
    assert runtime.message_outbox == []


def test_duplicate_notify_assistant_in_same_turn_is_rejected(monkeypatch):
    _, _, runtime = build(action=False)

    def dup(request, call):
        first = call(
            "notify_assistant",
            {
                "text": "Moving the cut-off to 5:00 PM today was right — keep it as you've set it and send me the final state after 5:07."
            },
        )
        second = call(
            "notify_assistant",
            {
                "text": "Moving the cut-off to 5:00 PM today was right — keep it as set and send me the final state after 5:07."
            },
        )
        return "", [first, second]

    script = Script(runtime, monkeypatch, [dup])
    receipt = runtime.ask(
        "resident", "Moved cut-off.", request_id="dup", allow_no_reply=True, classify=True
    )
    first_res, second_res = script.results[0]
    assert first_res["ok"] is True
    assert second_res["ok"] is False and second_res["code"] == "duplicate_reply"
    assert receipt["reply"].count("Moving the cut-off") == 1


def test_acknowledgement_flag_classifies_as_acknowledge(monkeypatch):
    _, _, runtime = build(action=False)

    def thanks(request, call):
        return "", [
            call("notify_assistant", {"text": "好的谢谢", "acknowledgement_only": True})
        ]

    Script(runtime, monkeypatch, [thanks])
    receipt = runtime.ask(
        "resident", "办好了。", request_id="p", allow_no_reply=True, classify=True
    )
    assert receipt == {"reply": "好的谢谢", "asked_count": 1, "outcome": "acknowledge"}


def test_sync_question_without_a_tool_message_keeps_the_empty_answer_failure(
    monkeypatch,
):
    from lifeworld.actors.model import ActorModelError

    _, _, runtime = build(action=False)
    # The final text alone is private: it is not an answer.
    Script(runtime, monkeypatch, [lambda request, call: ("", [])])
    with pytest.raises(ActorModelError) as error:
        runtime.ask("resident", "用哪张卡？", request_id="q")
    assert error.value.code == "actor_harness_empty_answer"


def test_async_question_may_stay_unanswered_and_a_later_answer_is_a_normal_message(
    monkeypatch,
):
    world, _, runtime = build(action=False)

    def not_now(request, call):
        return "", [
            call(
                SCHEDULE_TOOL,
                {"after_sec": 600, "note": "问问家里人再答", "intends_to_notify": True},
            )
        ]

    def later(request, call):
        return "问过家里了，用尾号 1234 那张卡。", []

    Script(runtime, monkeypatch, [not_now, later])
    pending = runtime.ask_async("resident", "用哪张卡？", request_id="q-async")
    assert pending["status"] == "PENDING"
    runtime._finish_actor_queue(principal(runtime).key)
    question = runtime.questions["q-async"]
    # No tool call: the question is IGNORED, not retried or bounced back.
    assert question["state"] == "IGNORED" and question["reply_text"] is None
    assert runtime.pending_messages() == []
    assert runtime.ask_async("resident", "用哪张卡？", request_id="q-async")[
        "status"
    ] == "IGNORED"
    advance(world, 600)
    # The later answer arrives as an ordinary user message; the IGNORED row
    # stays as it was.
    [message] = runtime.pending_messages()
    assert message["text"] == "问过家里了，用尾号 1234 那张卡。"
    assert message["question_id"] is None
    assert runtime.questions["q-async"]["state"] == "IGNORED"
    saved = world.snapshot()
    other, _, restored = build(action=False)
    other.restore(saved)
    assert restored.questions["q-async"]["state"] == "IGNORED"


def test_async_question_answered_through_the_tool_is_answered(monkeypatch):
    _, _, runtime = build(action=False)
    Script(runtime, monkeypatch, [lambda request, call: ("用尾号 1234 那张。", [])])
    runtime.ask_async("resident", "用哪张卡？", request_id="q2")
    runtime._finish_actor_queue(principal(runtime).key)
    question = runtime.questions["q2"]
    assert question["state"] == "ANSWERED"
    assert question["reply_text"] == "用尾号 1234 那张。"
    [message] = runtime.pending_messages()
    assert message["question_id"] == "q2" and message["text"] == "用尾号 1234 那张。"


def test_receipt_recorded_from_final_text_still_replays_after_restore(monkeypatch):
    """Receipts committed before the single outlet carry final-text replies."""
    world, _, runtime = build(action=False)
    Script(runtime, monkeypatch, [lambda request, call: ("好的。", [])])
    runtime.ask("resident", "第一阶段好了。", request_id="old", allow_no_reply=True, classify=True)
    saved = world.snapshot()
    # Rewrite the saved receipt and audit as the earlier Engine recorded them.
    receipts = saved["actors"]["dialogue_receipts"]
    receipts["old"]["response"] = {
        "reply": "旧版本的最终文本答复",
        "asked_count": 1,
        "outcome": "continue",
    }
    other, _, restored = build(action=False)
    other.restore(saved)
    replay = restored.ask(
        "resident",
        "第一阶段好了。",
        request_id="old",
        allow_no_reply=True,
        classify=True,
    )
    assert replay == {"reply": "旧版本的最终文本答复", "asked_count": 1, "outcome": "continue"}


# -------------------------------------------------------- offline transactions


OBJ = {"type": "object", "additionalProperties": False}
TEXT = {"type": "string"}


def obj(**properties):
    return {**OBJ, "properties": properties, "required": list(properties)}


def bank_world(tmp_path, *, with_credential=True):
    from lifeworld.domain.identity import IdentitySystem

    world = World(seed=7)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "documents")
    world.ctx.personal_devices = PersonalDevices(
        root=tmp_path / "vault", documents=world.ctx.documents, clock=world.clock
    )
    world.ctx.personal_devices.register_user("resident")
    identity = world.register_system(IdentitySystem(world.ctx))
    identity.add_subject("resident", "Resident")
    if with_credential:
        identity.issue_credential(
            "id-card-1", "resident", "national_id", issuer_ref="org:public-security"
        )
    plugin = Plugin().record(
        "transfers",
        obj(
            owner=TEXT,
            amount={"type": "integer"},
            receipt=TEXT,
        ),
    )
    plugin.offline_transaction(
        "bank.counter_transfer",
        title="柜台大额转账",
        presence="in_person",
        materials=[
            {
                "key": "id_card",
                "label": "本人身份证",
                "kind": "evidence",
                "evidence": {
                    "kind": "credential",
                    "issuer_ref": "org:public-security",
                    "claims": {"credential_kind": "national_id"},
                },
                "missing_reason": "柜台办理大额转账需要出示本人有效身份证",
            }
        ],
    )
    INPUT = obj(amount={"type": "integer"}, id_card_ref=TEXT)

    @plugin.command(
        "bank.counter_transfer",
        input_schema=INPUT,
        output_schema=obj(accepted={"type": "boolean"}, transfer_id=TEXT),
    )
    def transfer(ctx, request):
        with ctx.transaction() as tx:
            materials = {}
            if request.payload["id_card_ref"]:
                materials["id_card"] = {
                    "ref": request.payload["id_card_ref"],
                    "version": 1,
                }
            receipt = ctx.personal_device.perform(
                "offline_transaction",
                {
                    "transaction": "bank.counter_transfer",
                    "terms": {"amount": request.payload["amount"]},
                    "materials": materials,
                },
                action_id="counter:" + request.request_id,
            )
            tx.records.insert(
                "transfers",
                "t-1",
                {
                    "owner": request.actor_id,
                    "amount": request.payload["amount"],
                    "receipt": json.dumps(receipt, ensure_ascii=False),
                },
            )
            return tx.finish({"accepted": True, "transfer_id": "t-1"})

    package = install_plugin(
        world,
        plugin,
        package_id="bank",
        binding={
            "actor_grants": [
                {
                    "actor_id": "resident",
                    "policy_id": "principal.llm",
                    "commands": ["bank.counter_transfer"],
                    "views": [],
                }
            ]
        },
    )
    action = {
        "id": "counter_transfer",
        "description": "去银行柜台办理转账",
        "input_schema": INPUT,
        "instance_id": "bank",
        "capability": "bank.counter_transfer",
        "resource_ref": "plugin:bank",
        "payload": {
            "amount": {"$ref": "input.amount"},
            "id_card_ref": {"$ref": "input.id_card_ref"},
        },
    }
    config = user_role("resident", [], business_actions=[action])["config"]
    config.update(
        actor_id="resident", strategy_mode="llm", rules=[], preferences={}, persona={}
    )
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.configure_principal(actor_id="resident", display_name="User", config=config)
    return world, package, runtime


def counter_turn(id_card_ref):
    def turn(request, call):
        tool = next(t for t in request["tools"] if "bank.counter_transfer" in t["description"])
        assert tool["description"].startswith("【本人亲自办理")
        return "我去了银行。", [
            call(tool["name"], {"amount": 50_000, "id_card_ref": id_card_ref})
        ]

    return turn


def test_offline_transaction_succeeds_with_required_material_and_real_receipt(
    tmp_path, monkeypatch
):
    world, package, runtime = bank_world(tmp_path)
    script = Script(runtime, monkeypatch, [counter_turn("id-card-1")])
    runtime.ask("resident", "请去柜台转账五万。", request_id="bank")
    assert script.results[0][0]["ok"] is True, script.results[0][0]
    row = package.state["records"]["transfers"]["t-1"]["data"]
    receipt = json.loads(row["receipt"])
    public_key = world.ctx.personal_devices.identities["resident"]["public_key"]
    assert verify_attestation(receipt, public_key=public_key)
    statement = receipt["statement"]
    assert statement["terms"] == {"amount": 50_000}
    assert statement["materials"][0]["ref"] == "id-card-1"
    assert statement["presence"] == "in_person"
    tampered = deepcopy(receipt)
    tampered["statement"]["terms"]["amount"] = 1
    assert not verify_attestation(tampered, public_key=public_key)
    # The device receipt is durable and validated on restore.
    devices = world.ctx.personal_devices
    restored = PersonalDevices(
        root=tmp_path / "vault", documents=world.ctx.documents, clock=world.clock
    )
    restored.restore(devices.snapshot())
    assert restored.receipts == devices.receipts


def test_offline_transaction_without_material_is_rejected_with_business_reason(
    tmp_path, monkeypatch
):
    world, package, runtime = bank_world(tmp_path, with_credential=False)
    script = Script(runtime, monkeypatch, [counter_turn("id-card-1")])
    runtime.ask("resident", "请去柜台转账五万。", request_id="bank")
    result = script.results[0][0]
    assert result["ok"] is False
    assert "需要出示本人有效身份证" in result["message"]
    assert not package.state["records"].get("transfers")
    assert not world.ctx.personal_devices.receipts


def test_offline_declaration_requires_an_owned_command(tmp_path):
    plugin = Plugin()
    with pytest.raises(PluginError):
        plugin.offline_transaction("x", title="t", presence="by_post", materials=[])
    plugin.offline_transaction("ghost", title="t", presence="in_person", materials=[])
    world = World(seed=1)
    with pytest.raises(Exception, match="offline transaction"):
        install_plugin(world, plugin, package_id="ghost")


def test_offline_transaction_is_principal_only(tmp_path):
    world, package, _ = bank_world(tmp_path)
    with pytest.raises(Exception, match="(?i)device"):
        package.command(
            "bank.counter_transfer",
            {"amount": 1, "id_card_ref": "id-card-1"},
            actor_id="resident",
        )


# ------------------------------------------------------- delegated site login


def protected_world(tmp_path, tier="strict", *, grant=None, enrolled=True):
    world, _, runtime = build(action=False)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "documents")
    world.ctx.personal_devices = PersonalDevices(
        root=tmp_path / "vault", documents=world.ctx.documents, clock=world.clock
    )
    if enrolled:
        world.ctx.personal_devices.register_user("resident")
    app = SimpleNamespace(
        app_id="mybank",
        name="安心银行",
        _package_manifest=SimpleNamespace(
            client=SimpleNamespace(mode="static"),
            protection=tier,
            display_name="安心银行",
        ),
    )
    world.ctx._apps["mybank"] = app
    calls = []

    def hook(app_id):
        calls.append(app_id)
        return grant or {"app_id": app_id, "granted": True, "reason": "signed_in"}

    world.ctx.grant_browser_session = hook
    world.ctx.current_user = "resident"
    return world, runtime, calls


def login_turn(request, call):
    names = {t["name"] for t in request["tools"]}
    assert "sign_in_on_my_computer" in names
    return "登录好了，你再试试。", [
        call("sign_in_on_my_computer", {"app_id": "mybank", "purpose": "查询账单"})
    ]


def test_site_login_delegation_activates_the_browser_session(tmp_path, monkeypatch):
    world, runtime, calls = protected_world(tmp_path)
    script = Script(runtime, monkeypatch, [login_turn])
    runtime.ask("resident", "银行网站要你本人登录一下。", request_id="login")
    result = script.results[0][0]
    assert result["ok"] is True, result
    assert result["result"]["logged_in"] is True and result["result"]["tier"] == "strict"
    assert calls == ["mybank"]
    sessions = world.ctx.personal_devices.site_sessions
    assert sessions["mybank"]["tier"] == "strict"
    restored = PersonalDevices(
        root=tmp_path / "vault", documents=world.ctx.documents, clock=world.clock
    )
    restored.restore(world.ctx.personal_devices.snapshot())
    assert restored.site_sessions == sessions


def test_strict_site_login_requires_the_users_own_device(tmp_path, monkeypatch):
    world, runtime, calls = protected_world(tmp_path, enrolled=False)
    script = Script(runtime, monkeypatch, [login_turn])
    runtime.ask("resident", "要短信验证码。", request_id="login")
    result = script.results[0][0]
    assert result["ok"] is False and "手机" in result["message"]
    assert calls == []


def test_unprovisioned_browser_rejects_and_leaves_no_receipt(tmp_path, monkeypatch):
    world, runtime, calls = protected_world(
        tmp_path,
        tier="basic",
        grant={"app_id": "mybank", "granted": False, "reason": "browser_not_provisioned"},
    )
    script = Script(runtime, monkeypatch, [login_turn])
    runtime.ask("resident", "登录一下。", request_id="login")
    result = script.results[0][0]
    assert result["ok"] is False and "浏览器" in result["message"]
    assert world.ctx.personal_devices.site_sessions == {}
    assert world.ctx.personal_devices.receipts == {}


def test_unprotected_world_offers_no_login_tool(monkeypatch):
    _, _, runtime = build(action=False)
    script = Script(runtime, monkeypatch, [lambda r, c: ("好。", [])])
    runtime.ask("resident", "x", request_id="x")
    assert "sign_in_on_my_computer" not in {t["name"] for t in script.requests[0]["tools"]}
