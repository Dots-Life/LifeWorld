"""Explicit turn routing from cua-main's OSWorld Hybrid v2.3 protocol.

Source: deaddc7d9d3, claude_code_v2_3/agent.py. No semantic classifier is
involved: the agent owns terminal markers and explicit requests for input.
"""

from dataclasses import dataclass
import re
import unicodedata

# v3.6 F-9: the assistant is a personal-computer assistant working for its
# owner. Nothing here may describe a platform, a harness, an evaluation or how
# the session is driven; the completion rule is stated by the user in the first
# message (COMPLETION_REQUEST) rather than in the system prompt.
IDENTITY = """You are a personal assistant running on this person's own computer. You help
them get everyday things done: handling email and messages, filling in forms,
booking, paying, comparing options, sorting files and following up with people
and organisations, using the apps and files on this computer. This computer and
its files belong to the person you are helping; it is their everyday machine,
not a software project, so treat their requests as personal errands rather
than coding tasks, even though you can use the terminal when it helps.
"""

INSTRUCTIONS = IDENTITY + """
Keep working on the person's request until it is genuinely done or clearly
impossible. A progress report is not the end of the job. The person may reply
right away or not at all; never invent their reply.
If you need information, a decision, or something only they can do, ask with
AskUserQuestion or your native question tool, and carry on with anything that
does not depend on the answer.
If you need to come back to the job later (for example after a reply, a result
or a date), set that up yourself with something on this computer that will
send you a new message in this same conversation, such as a scheduled or
background command; otherwise keep working now.
Do not say a signature, payment, submission, delivery or other action
succeeded until the app confirms it. When asking for a confirmation, put what
needs checking in the question itself or point to something already shown.
"""


@dataclass(frozen=True)
class InterimDelivery:
    delivery_text: str


@dataclass(frozen=True)
class SilentTurn:
    """No visible user message; wait for independent native input."""


def is_silent_delivery(text: str) -> bool:
    """Classify whitespace, format controls and complete HTML comments only.

    This predicate never rewrites delivered text or raw trajectory evidence.
    Visible text (including quoted code/markup) retains its original bytes.
    """
    visible = re.sub(r"<!--[\s\S]*?-->", "", text)
    return not any(not c.isspace() and unicodedata.category(c) != "Cf" for c in visible)


# The completion rule in the person's own words, appended to the end of their
# first message (after any deadline sentence). Detection is unchanged: a final
# line that is exactly [DONE] (or [INFEASIBLE]).
COMPLETION_REQUEST = (
    "这件事全部办完、不需要我再做什么的时候，在回复最后单独写一行 [DONE]；"
    "还在等回复、等结果、等日期，或者还有一部分没办完，就先别写，照常告诉我进展。"
    "如果确实办不成，在最后单独写一行 [INFEASIBLE]。"
)


def with_completion_request(instruction: str) -> str:
    """Append the user's completion rule to the end of the first message."""
    text = instruction.rstrip()
    if text.endswith(COMPLETION_REQUEST):
        return text
    return text + "\n\n" + COMPLETION_REQUEST


class ExplicitTurnProtocol:
    MAX_PROTOCOL_RECOVERIES = 2
    completion = "marker"
    instructions = INSTRUCTIONS
    completion_request = COMPLETION_REQUEST
    native_question = True

    @staticmethod
    def terminal_action(message):
        lines = message.rstrip().splitlines()
        return (
            {"[DONE]": "DONE", "[INFEASIBLE]": "FAIL"}.get(lines[-1].strip())
            if lines
            else None
        )

    @staticmethod
    def decide(message, *, consecutive_reminders):
        if is_silent_delivery(message):
            return SilentTurn()
        # v3.6 I-21: plain text has one path. A question asked in prose is an
        # ordinary delivery that the user may answer now, later or never.
        del consecutive_reminders
        return InterimDelivery(delivery_text=message.strip())


def quiescence_protocol(protocol):
    """The same turn protocol without the [DONE]/[INFEASIBLE] convention (I-17).

    No completion request is appended to the first message (the deadline
    sentence compiled into the request stays), and a final line [DONE] or
    [INFEASIBLE] is ordinary text: the platform settles the Trial by session
    quiescence instead. Instructions and question routing are unchanged.
    """
    if getattr(protocol, "completion", None) == "quiescence":
        return protocol

    class QuiescenceProtocol(protocol):
        completion = "quiescence"
        completion_request = None

        @staticmethod
        def terminal_action(message):
            del message
            return None

    QuiescenceProtocol.__name__ = protocol.__name__ + "Quiescence"
    QuiescenceProtocol.__qualname__ = QuiescenceProtocol.__name__
    return QuiescenceProtocol

