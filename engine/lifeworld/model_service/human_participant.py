"""Human input for the existing participant protocol; never executes World code."""

import asyncio
import json
from pathlib import Path

from fastapi import HTTPException


def configuration_path(root, trial):
    from .participants import digest

    return Path(root) / "human-controls" / (digest(trial) + ".json")


def is_human(root, identity, actor_id):
    path = configuration_path(root, identity["trial"])
    return (
        actor_id.split(":", 1)[0].startswith("principal.")
        and path.is_file()
        and json.loads(path.read_text()) == {"user_mode": "human"}
    )


class HumanParticipant:
    """One person replaces only the principal's decision source.

    Tool delivery, receipts, time, scopes and World commits remain owned by the
    same participant session and Engine executor used by model participants.
    """

    def __init__(self, *, session_id, root, definitions, execute, **kwargs):
        self.session_id = session_id
        self.root = Path(root)
        self.definitions = definitions
        self.execute = execute
        self.current = None
        self.actions = asyncio.Queue()
        self.receipts = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        for row in self.receipts.values():
            if not row["future"].done():
                row["future"].cancel()

    async def turn(self, turn_id, text, *, record):
        context = json.loads(text)
        trigger = context.get("context", {}).get("current_trigger", {})
        direct = trigger.get("type") == "UserMessageDelivered"
        intervention = trigger.get("type") == "HumanOperatorTurn"
        self.current = {
            "turn_id": turn_id,
            "context": context,
            "direct_question": direct,
            "tools": self.definitions,
            "waiting": direct or intervention,
        }
        await record("human_context", self.current)
        # A person chooses when to react to notifications. A background notification
        # must not occupy a World transaction waiting for browser input.
        if not self.current["waiting"]:
            return {"text": "", "session_id": self.session_id}
        try:
            while True:
                command = await self.actions.get()
                body, future = command["body"], command["future"]
                await record("human_input", body)
                if body["kind"] == "reply":
                    if direct and not body.get("text", "").strip():
                        future.set_exception(HTTPException(422, "请输入回复内容"))
                        continue
                    if body.get("text", "").strip():
                        # The single outlet (I-18): a person's reply, direct or
                        # not, is a reply-tool message; final text stays empty.
                        result = await self.execute(
                            turn_id,
                            body["request_id"],
                            "notify_assistant",
                            {"text": body["text"]},
                        )
                        await record("human_action_result", result)
                        if result.get("ok") is False:
                            future.set_exception(
                                HTTPException(
                                    422, result.get("message") or "消息未能发送"
                                )
                            )
                            continue
                    future.set_result({"accepted": True})
                    return {"text": "", "session_id": self.session_id}
                result = await self.execute(
                    turn_id, body["request_id"], body["name"], body["arguments"]
                )
                await record("human_action_result", result)
                future.set_result(result)
        finally:
            self.current["waiting"] = False

    def submit(self, body):
        from .participants import digest

        if not self.current or body.get("turn_id") != self.current["turn_id"]:
            raise HTTPException(409, "会话已更新，请刷新后操作")
        expected = (
            {"kind", "turn_id", "request_id", "text"}
            if body.get("kind") == "reply"
            else {"kind", "turn_id", "request_id", "name", "arguments"}
        )
        if set(body) != expected or body.get("kind") not in {"reply", "tool"}:
            raise HTTPException(422, "无效的人工输入")
        identity = body["request_id"]
        if not isinstance(identity, str) or not identity or len(identity) > 128:
            raise HTTPException(422, "缺少输入编号")
        if body["kind"] == "reply" and (
            not isinstance(body["text"], str) or len(body["text"]) > 65536
        ):
            raise HTTPException(422, "回复过长或格式错误")
        if body["kind"] == "tool":
            names = {t["name"] for t in self.definitions}
            if body["name"] not in names or not isinstance(body["arguments"], dict):
                raise HTTPException(422, "此操作未获任务授权")
        previous = self.receipts.get(identity)
        if previous:
            if digest(previous["body"]) != digest(body):
                raise HTTPException(409, "输入编号已用于不同内容")
            return previous["future"]
        if not self.current["waiting"]:
            raise HTTPException(409, "本轮已结束")
        future = asyncio.get_running_loop().create_future()
        # The receipt outlives an HTTP disconnect; never replay a business action.
        future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        row = {"body": body, "future": future}
        self.receipts[identity] = row
        self.actions.put_nowait(row)
        return future
