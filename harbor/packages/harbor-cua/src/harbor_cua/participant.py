"""Native Claude connection shared by desktop and engine-tool participants.

This layer owns no world, role, completion policy, or provider response parser.
The caller owns the lifetime; a native ResultMessage ends a turn, not a session.
"""

from __future__ import annotations

from claude_agent_sdk import ClaudeSDKClient


class ClaudeParticipantSession:
    def __init__(self, options, *, transport=None):
        if bool(options.session_id) == bool(options.resume):
            raise ValueError(
                "a participant requires exactly one stable new or resumed native session ID"
            )
        self.session_id = options.resume or options.session_id
        self.client = ClaudeSDKClient(options=options, transport=transport)

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.client.__aexit__(*args)

    async def submit(self, text: str | list[dict], identity: str):
        async def message():
            yield {
                "type": "user",
                "uuid": identity,
                "message": {"role": "user", "content": text},
                "parent_tool_use_id": None,
                "session_id": self.session_id,
            }

        await self.client.query(message(), session_id=self.session_id)

    def messages(self):
        return self.client.receive_messages()
