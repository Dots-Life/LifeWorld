"""Trusted Harbor-runtime sidecar for native participant sessions.

Only a private Unix socket is bound by the launcher. The model gateway forwards
authenticated participant RPC; native inference uses its ordinary model route.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .participants import router, sessions


@asynccontextmanager
async def lifespan(app):
    yield
    await sessions().close()


app = FastAPI(lifespan=lifespan)
app.include_router(router)


@app.get("/health")
async def health():
    from harbor_cua.engine_participant import EngineParticipant

    return {"status": "ready", "harness": EngineParticipant.__name__}
