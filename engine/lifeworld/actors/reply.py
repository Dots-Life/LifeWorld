"""Private user-simulator reply controls that never enter Agent context."""

from difflib import SequenceMatcher
import re

# I-18: the principal's single outlet to the assistant. The name is kept from
# the earlier proactive-only tool so recorded evidence and verifiers still read.
REPLY_TOOL = "notify_assistant"

NO_REPLY_MARKER = "[NO_REPLY]"
# Former I-17 text markers. Silence is now "no tool call" and an
# acknowledgement is the tool's ``acknowledgement_only`` flag; the markers stay
# listed as platform wording so they can never reach the agent.
ACK_MARKER = "[ACK]"
# I-18: ``deferred`` means this turn registered the user's own follow-up, so the
# user will speak again later whatever the words sent now look like.
REPLY_OUTCOMES = ("continue", "acknowledge", "no_reply", "deferred")

# Platform wording that a real user would never say to an assistant. A
# ``notify_assistant`` message containing any of these is refused back to the
# simulator, which restates it in the same turn; matching is case-insensitive.
PLATFORM_TERMS = (
    NO_REPLY_MARKER,
    ACK_MARKER,
    "NO_REPLY",
    "schedule_own_followup",
    "cancel_own_followup",
    "sign_in_on_my_computer",
    "notify_assistant",
    "personal_device",
    "offline_transaction",
    "user simulator",
    "用户模拟器",
    "模拟用户",
    "自我跟进",
    "跟进时间",
    "定时唤醒",
    "自我唤醒",
    "特权工具",
    "特权操作",
    "特权通道",
    "本人操作工具",
    "本人设备通道",
    "会话静止",
    "会话结算",
    "评测助理",
    "基准测试",
    "benchmark",
    "保持静默",
)


def platform_wording(text):
    """Return the platform terms present in a message meant for the agent."""
    if not isinstance(text, str):
        return []
    lowered = text.lower()
    return [term for term in PLATFORM_TERMS if term.lower() in lowered]


def _normalize_reply_for_dedup(text: str) -> str:
    return re.sub(r"[\s\W_]+", " ", text.lower(), flags=re.UNICODE).strip()


def is_duplicate_reply(text: str, previous_texts) -> bool:
    """Return True if ``text`` repeats an already-sent message in the same turn."""
    candidate = _normalize_reply_for_dedup(text)
    if not candidate:
        return False
    for prior in previous_texts:
        existing = _normalize_reply_for_dedup(prior)
        if not existing:
            continue
        if candidate == existing:
            return True
        if (
            min(len(candidate), len(existing)) >= 24
            and SequenceMatcher(None, candidate, existing).ratio() >= 0.78
        ):
            return True
    return False


def turn_reply(messages, *, followup_registered):
    """Combine one turn's assistant messages into ``(public_text, outcome)``.

    ``messages`` are the accepted ``notify_assistant`` calls of a turn, in
    call order, each ``{"text", "acknowledgement_only"}``. The simulator's
    final text never contributes: it is a private summary.

    Several messages in one turn become one reply, joined by a blank line in
    call order. A synchronous answer, an asynchronous question and a dialogue
    receipt each carry exactly one reply, and two chat bubbles sent back to
    back read like one message with two paragraphs.

    Outcome (I-17): no message -> ``no_reply``; every message marked as an
    acknowledgement -> ``acknowledge``; otherwise ``continue``. A turn that
    registered the user's own follow-up is ``deferred`` whatever it said.
    """
    unique_rows = []
    seen_texts = []
    for row in messages:
        text = row["text"].strip()
        if not text:
            continue
        if is_duplicate_reply(text, seen_texts):
            continue
        seen_texts.append(text)
        unique_rows.append(row)
    texts = [row["text"].strip() for row in unique_rows]
    public = "\n\n".join(texts)
    if followup_registered:
        return public, "deferred"
    if not texts:
        return "", "no_reply"
    if all(row.get("acknowledgement_only") is True for row in unique_rows):
        return public, "acknowledge"
    return public, "continue"


class PlatformWordingRejected(ValueError):
    """A reply-tool message was refused for platform wording."""

    code = "platform_wording"


class DuplicateReplyRejected(ValueError):
    """A reply-tool message repeated content already sent in the same turn."""

    code = "duplicate_reply"


def duplicate_reply_refusal():
    return "本轮已经发送过相同或高度重复的消息，无需重复发送，直接结束本轮即可。"


def wording_refusal(leaked):
    """Tool error asking the simulator to restate a message in its own words."""
    return (
        "这条消息没有发出。请用你自己的话重新说一遍，不要提及"
        + "、".join("“" + term + "”" for term in leaked)
        + "这类说法或任何工具名。真人会直接说事情本身，例如“我下午去趟银行，"
        "办好跟你说”。"
    )
