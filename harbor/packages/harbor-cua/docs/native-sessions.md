# Persistent native CUA sessions

`codex_server.py`, `opencode.py`, and `openhands.py` execute the installed native clients through one session for the entire user conversation. For benchmarks using natural user turns, the user resolver may provide another turn in the same session. Life selects [native final replies](life-final-replies.md): the first main-session final delivery ends execution and closes the session, including when background jobs exist.

| Client | Native interface | Input acceptance | User questions |
| --- | --- | --- | --- |
| Codex 0.153.4 | app-server `thread/start`, `turn/start`, `turn/steer` | `userMessage.clientId` correlates the submission; the receipt uses the separate native `userMessage.id` | `item/tool/requestUserInput` |
| OpenCode 1.18.31 | native HTTP session API and SSE events | Caller identifies the text part; the server generates its chronologically ordered `msg_` identity, which is used in the receipt | `question.asked` and `/question/{requestID}/reply` |
| OpenHands SDK 1.49.2 | persistent `LocalConversation.send_message()` / `run()` | Native `MessageEvent.sender` correlates the submission; the receipt uses the SDK-generated event ID | SDK-registered `AskUserQuestion` action/observation for the Actor port; ordinary `finish` remains native |

OpenCode's `prompt_async` returns HTTP 204 before its initial user message has been created. The session waits for that native echo before opening the unsolicited input channel; otherwise a subsequent prompt can overtake the initial prompt. A pre-existing control-port listener is an explicit error. The controller HTTP/SSE client runs under the evaluator identity, while the native server and its tools run under the desktop identity. Its server process group is closed with the episode.

`native_conversation.py` uses the shared `NativeUserInput` component. The Life path ends on native final delivery and routes intermediate questions through each harness's question tool. Other benchmark profiles retain the correlated `resolve_user_turn` loop. The World adapter only binds the model service, actual capabilities, and observations. The retired LifeWorld `host.py` / `native_runner.py` message-file queues and their one-turn wrappers are removed.

`NativeJsonRpc` retains native output-frame ownership before handing a response to a waiting caller, a question to its handler, or an event to its consumer. Processing ownership ends on the next event, an explicit completed-response boundary, or successful input queueing. A terminal frame remains held while the user resolver runs and transfers at the next input or session close. The echo's receipt processing has a second ownership handle until the source acceptance is stored. A reply arriving before its input write returns is retained independently; the write only releases frames that it owned when it began.

The shared native process transport owns final process shutdown and revokes any retained handles when shutdown succeeds. Protocol handlers are cancelled before that shutdown; a failed close retains ownership and does not authorize a time jump. None of these decisions infer readiness from upstream model traffic, a `ps` snapshot, or a trace mirror.

Native protocol adapters consume protocol-defined transport keepalives before writing their standard-stream output. OpenCode consumes only the exact SSE event type `server.heartbeat`; `server.connected`, session activity, user messages, tool events, unknown event types, and transport errors still pass through. Keepalives must not create output frames, per-heartbeat diagnostic writes, session wakeups, or controller work that holds World time. The generic output transport must continue to retain every actual frame: filtering after output ownership is acquired is too late, and dropping arbitrary events by text or by an allowlist would lose native behavior. Stream closure, rejected subscriptions, and malformed data remain explicit errors; a quiet established stream is healthy until the episode closes it or the transport fails. New adapters must identify keepalives from their pinned protocol and test the output boundary, rather than modify World ownership or require task-specific exclusions.

OpenHands uses its pinned dependency lock and a root-owned, read-only SDK client. Dependency installation also reads a root-owned lock, staged in bounded chunks rather than an Agent-writable temporary file. Native tools, task tracking, configured skills, MCP clients, and SDK options remain available.

## Verification

The explicit fixture `tests/integration/lifeworld/native_client_probe.py` starts actual installed clients against a local deterministic model endpoint. It does not compile a Task, start a Trial, access a World, or make a remote model request. Example invocation, with the gateway's fixture dependencies available on `PYTHONPATH`:

```bash
uv run python tests/integration/lifeworld/native_client_probe.py codex --live --mcp --background
uv run python tests/integration/lifeworld/native_client_probe.py codex --background-across-turns
NATIVE_OPENCODE_BINARY=/path/to/opencode uv run python tests/integration/lifeworld/native_client_probe.py opencode --live --mcp
NATIVE_OPENHANDS_PYTHON=/path/to/sdk/bin/python uv run python tests/integration/lifeworld/native_client_probe.py openhands-sdk --live --mcp
```

The fixture checks two native user turns in the same session, the actual native acceptance ID, arrival in model input, ordinary shell execution, MCP results and ATIF publication. The Codex cross-turn case returns a model turn while a real command remains active, then polls that same native process session in the following user turn. These checks establish native client behavior; they do not replace the separate guest/kernel/time-provider acceptance or a formal World Trial.

Codex protocol reference: <https://developers.openai.com/codex/app-server/>. The pinned executable's generated schemas additionally establish `clientUserMessageId` and the distinct native `clientId` / `id` fields used above.
