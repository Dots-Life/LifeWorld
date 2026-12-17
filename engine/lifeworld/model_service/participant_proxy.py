"""Private Unix-socket relay, independent of the gateway's Python dependencies."""

import os

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from .dump import state_root
from .participants import authenticate
from .participant_transport import read_rpc_body

router = APIRouter()


@router.api_route("/participants/{path:path}", methods=["GET", "POST", "DELETE"])
async def relay(request: Request, path: str):
    await authenticate(request)
    payload = await read_rpc_body(request)
    transport = httpx.AsyncHTTPTransport(
        uds=os.environ.get("LIFEWORLD_PARTICIPANT_SOCKET")
        or str(state_root() / "participants.sock")
    )
    try:
        async with httpx.AsyncClient(transport=transport, timeout=35) as client:
            response = await client.request(
                request.method,
                "http://participant/participants/" + path,
                content=payload,
                headers={
                    "authorization": request.headers["authorization"],
                    "content-type": "application/json",
                },
            )
    except httpx.TransportError:
        raise HTTPException(503, "participant harness service is unavailable") from None
    return Response(
        response.content,
        status_code=response.status_code,
        media_type="application/json",
    )
