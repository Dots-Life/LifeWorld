# Life native completion and dormant phases

Life runs one native main conversation across phase deliveries. Only an exact final
line `[DONE]` completes the task and `[INFEASIBLE]` records a terminal failure.
Ordinary final text is delivered to the User Simulator. The simulator can return
an immediate reply, which is submitted as a normal native user turn, or remain
silent. On silence the Host starts an ordinary guest `sleep` to fast-forward World
time while waiting on the native event stream. The controller never creates a
`[WAKE ...]` message or injects a continuation.

A later request must come from the Agent's own harness mechanism: a native cron,
a background listener, or a background command that sends a new request to the
same session using that harness's normal CLI/protocol. When a native event
arrives, the active fast-forward sleep is cancelled and the same session continues.
If the Agent created no such mechanism and the User Simulator stays silent, the
session remains dormant until Harbor's normal agent timeout. That timeout is the
accepted terminal outcome.

Intermediate questions use the harness's native question tool or the explicit
`I need your input to continue: ` prefix. Question replies and other late Actor
messages retain native identities and acceptance receipts. A question does not
block unrelated work.

| Pinned harness | Main-session completion fact | Question routing | Native prompt binding |
| --- | --- | --- | --- |
| Claude Code 2.1.170, Agent SDK 0.2.157 | Root-session `ResultMessage`, with final result text; intermediate/child `AssistantMessage` text cannot seal it | Native `AskUserQuestion` permission callback | Native preset system prompt append |
| Codex 0.153.4 | Root-thread `turn/completed` plus its final `agentMessage`; prose before a subsequent tool is discarded as a final candidate | `item/tool/requestUserInput`; native default-mode feature is enabled | `thread/start.developerInstructions` |
| OpenCode 1.18.31 | Root-session assistant `finish=stop`, matching its accepted input, followed by root `idle` | Native `question.asked` and `/question/{id}/reply` | `prompt_async.system` |
| OpenHands SDK 1.49.2 | Main `LocalConversation.run()` reaches `finished`; the SDK extracts native `finish(message)` or its native final text event | `AskUserQuestion` registered through the SDK's public action/observation/tool interface | `AgentContext.system_message_suffix` |

OpenHands does not ship the desktop Actor question port as a built-in: the bridge registers the question tool while preserving the SDK's ordinary default `finish` and `think` tools. It adds no work fields to `finish`. Other native tools retain their own pinned-client limitations. In particular, arbitrary shell cron jobs or background tasks do not independently prolong the Life episode.

After a terminal `[DONE]` / `[INFEASIBLE]`, the native session closes with
`force=True`: the production endpoint first freezes the entire user cgroup, then
stops the primary process before graceful EOF/TERM handling can turn a background
shutdown notification into new model work. Detached user sessions are inside the
same cgroup. Other benchmark profiles keep ordinary graceful close.

Model/API, transport, native protocol, and iteration-limit failures retain their failure categories. A missing final message is not successful completion. Claude preserves its raw native results and per-result usage, using the last cumulative cost; input and Actor provenance remain identity-based. Child-session final text is retained in raw evidence but cannot complete the main trial.

Other benchmarks retain the existing CUA natural user-turn and marker protocols when they select those profiles. The Life protocol is selected explicitly by its native profiles.

## Verification

`test_claude_sdk_session.py`, `test_codex_final_session.py`, `test_opencode_final_session.py`, and `test_openhands_final_session.py` exercise actual pinned native executables against local deterministic model fixtures. They check question replies reaching later model calls, tool-prefacing prose, ordinary final delivery, and native finish without a schema extension. Claude/Codex additionally return final text while a real background command exists. Unit tests cover child-session isolation, late Actor input, exception ownership, cumulative usage, and legacy input provenance. These are native-client checks, not a full World Trial or proof of UML fast-forward.
