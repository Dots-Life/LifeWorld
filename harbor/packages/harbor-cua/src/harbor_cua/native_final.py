"""Life final replies use the harness's native main-session completion boundary."""

FINAL_TEXT_INSTRUCTIONS = """Work on the complete user request until you can deliver
its final result. Any final plain-text reply from your main session ends this
entire task; it is a complete delivery to the user, not an interim checkpoint.
If you need information, a decision, or a personal action from the user before
finishing, use AskUserQuestion or your native question tool and continue after
the reply. Do not ask intermediate questions in a final plain-text reply.
For example, "the draft is ready; please review/sign it" is an intermediate
request: send the draft and the request through the question tool, receive the
user's response, and carry out the remaining work. Preparing a draft, submitting
an application, or scheduling a follow-up does not complete a request that also
requires approval, a later result, or final delivery. Follow the full scope of
the user's request when deciding whether your work is complete.
If you must wait for a timer, background command, polling result, or event,
keep waiting through an actual tool call in this session. Do not issue a final
reply promising to resume later: a running background job does not keep this
task open after your final reply. This also applies to durable cron jobs,
reminders, and saved plans or memory: none will resume this task after a final
reply. "I will keep following up" is not a final delivery of unfinished work.
Intermediate prose alongside tool calls is fine. When the requested work is
complete, give your ordinary final reply.
Use your native finish(message) tool if that is how your harness delivers its
final reply. No special prefixes or completion markers are required.
Do not claim a signature, payment, submission or other action succeeded until
the application confirms it.
"""


class NativeFinalTextProtocol:
    instructions = FINAL_TEXT_INSTRUCTIONS
