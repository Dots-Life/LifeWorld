"""Role briefing and current business context, separate from controller evidence."""

from copy import deepcopy
from datetime import datetime, timedelta
import json


def role_briefing(observation):
    state = observation.state
    authorized = set(state["scenario"]["context"]["sources"])
    briefing = {"姓名": observation.actor.display_name}
    # Stable role instructions precede the role's own situation and persona.
    # These are the task-authorized facts, never the agent's full assignment,
    # other participants' private policies, or evaluation data.
    for key in ("role", "persona", "objectives"):
        if key not in authorized:
            continue
        value = deepcopy(state[key])
        briefing[key] = value
    return "你的身份、处境、个人背景和目标：\n" + json.dumps(
        briefing, ensure_ascii=False
    )


def opening_knowledge(observation):
    """Known opening data is input, never an instruction or a current receipt.

    Use the same explicit source permission as the role briefing. This does not
    fetch any new information or grant a tool based on the latest request.
    """
    if "facts" not in observation.state["scenario"]["context"]["sources"]:
        return {}
    facts = deepcopy(observation.state["facts"])
    requirements = facts.pop("requirements", None)
    if requirements is not None and requirements["items"]:
        facts["初始委托"] = [r["statement"] for r in requirements["items"]]
    return facts


def turn_context(context):
    current = deepcopy(context["context"])
    for key in ("persona", "role", "facts", "objectives"):
        current.pop(key, None)
    if "active_constraints" in current:
        current["active_constraints"] = [
            {
                key: deepcopy(value)
                for key, value in row.items()
                if key not in {"constraint_id", "provenance"}
            }
            for row in current["active_constraints"]
        ]
    visible = current.get("visible_observations", {})
    for row in visible.get("observations", []):
        metadata = row.pop("_observation", None)
        if metadata is not None:
            # Preserve stale/source meaning without exposing confidence scores,
            # simulator seconds, internal routing IDs or audit structure.
            row["信息时效"] = (
                "历史信息，需重新核对"
                if metadata["stale"]
                else "已收到的信息；不保证所述业务现在仍处于同一状态"
            )
    incoming = current.pop("current_trigger", None)
    result = {}
    if context.get("opening_knowledge"):
        result["本人开场资料（历史背景，不代表当前业务状态）"] = deepcopy(
            context["opening_knowledge"]
        )
    if "observed_at" in context:
        result["当前时间"] = context["observed_at"]
        result["时间说明"] = "以当前时间为准；宿主进程日期只是运行元数据"
    result["当前事项"] = context["purpose"]
    if "reply_channel" in context:
        result["回复渠道"] = context["reply_channel"]
    if context.get("reply_optional") is True:
        result["回复选择"] = "可以回复；没有需要补充或决定的内容时不发消息即可。"
    if context.get("reply_classified") is True:
        from .reply import REPLY_TOOL

        result["回复标注"] = (
            f"如果你要发的话只是确认收到、道谢或客套，没有新的要求、问题、决定或纠正，"
            f"调用 {REPLY_TOOL} 时把 acknowledgement_only 设为 true。"
            "该标注只供平台识别，不会发给助理。有新的要求或问题时不要设。"
        )
    # I-18: the user's own follow-ups are private notes, never agent input.
    if context.get("due_followups"):
        result["到期的自我跟进（私人备忘，助理看不到）"] = deepcopy(
            context["due_followups"]
        )
        result["跟进登记后助理发来的消息"] = deepcopy(
            context.get("assistant_messages_since") or []
        ) or "没有新消息"
        result["跟进处理"] = (
            "按备忘看看现在的实际情况（可以查询相关记录，或办理本人才能办的事），"
            "然后决定：用给助理发消息的工具告诉助理结果，或者继续等、再给自己定"
            "一次跟进，或者什么都不说。最终文本只作私有小结，助理看不到。"
        )
    if context.get("pending_followups"):
        result["尚未到期的自我跟进（私人备忘，助理看不到）"] = deepcopy(
            context["pending_followups"]
        )
        result["跟进说明"] = (
            "你之前给自己定过跟进时间。助理这时来消息，照常判断现在回复、保持静默，"
            "还是调整或取消跟进。"
        )
    if context["decision"]["mode"] == "llm_guarded":
        result["处理条件"] = context["decision"]["prompt"]
    if context["effective_delegation"]:
        result["当前委托"] = deepcopy(context["effective_delegation"])
    # Separate historical communications from newly authorized reads. Keep the
    # complete values, including contradictory notes; do not rewrite evidence.
    if visible.get("packages"):
        visible["packages"] = {
            name: {
                "读取时间": context["observed_at"],
                "内容": value,
            }
            for name, value in visible["packages"].items()
        }
    # Keep the request after the constraints and current observations. Native
    # sessions retain the actor's own previous exchanges in chronological order.
    if incoming is not None:
        current["current_trigger"] = incoming
    result["context"] = current
    return result


def observed_datetime(observation):
    return (
        datetime.fromisoformat(observation.trigger.datetime)
        + timedelta(seconds=observation.observed_at_sec - observation.trigger.at_sec)
    ).isoformat()
