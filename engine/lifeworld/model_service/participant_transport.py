"""Bound request bodies before buffering them at either participant boundary."""

from fastapi import HTTPException

from ..actors.rpc_limits import MAX_PARTICIPANT_RPC_BYTES


async def read_rpc_body(request):
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_PARTICIPANT_RPC_BYTES:
            raise HTTPException(413, "participant RPC payload exceeds 8 MiB")
        payload.extend(chunk)
    return bytes(payload)
