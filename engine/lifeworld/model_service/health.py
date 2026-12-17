"""Expose evidence failure before admitting another model request."""

import asyncio

from .dump import state_root
from .spool import admission_error
from starlette.responses import JSONResponse

from .io import dump_writer


class ModelEvidenceHealth:
    def __init__(self, app):
        self.app = app
        self.requests = asyncio.Semaphore(dump_writer.request_limit)

    async def __call__(self, scope, receive, send):
        cleanup = (
            scope.get("method") == "DELETE"
            and scope.get("path") == "/participants/sessions"
        )
        if scope["type"] == "http" and not cleanup:
            try:
                dump_writer.check_health()
            except RuntimeError:
                # Do not let LiteLLM's database auth-error handler obscure the
                # owned storage failure, or report a healthy but unusable model.
                response = JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "type": "model_evidence_unavailable",
                            "message": "Model evidence storage is unavailable",
                        }
                    },
                )
                return await response(scope, receive, send)
        if (
            scope["type"] == "http"
            and scope.get("method") == "POST"
            and scope.get("path")
            in {
                "/v1/messages",
                "/v1/chat/completions",
                "/v1/responses",
                "/responses",
            }
        ):
            async with self.requests:
                problem = await asyncio.to_thread(admission_error, state_root())
                if problem is not None:
                    return await JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "type": "model_evidence_capacity",
                                "message": problem,
                            }
                        },
                        headers={"Retry-After": "10"},
                    )(scope, receive, send)
                try:
                    dump_writer.check_health()
                except RuntimeError:
                    return await JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "type": "model_evidence_unavailable",
                                "message": "Model evidence storage is unavailable",
                            },
                        },
                    )(scope, receive, send)
                return await self.app(scope, receive, send)
        return await self.app(scope, receive, send)
