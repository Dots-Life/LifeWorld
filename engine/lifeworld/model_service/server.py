"""One model worker, with its own kernel-balanced listener and owned middleware."""

import argparse
import socket

from litellm import run_server
from litellm.proxy.proxy_server import app
import uvicorn

from .capacity import ResponsesCapacityErrors
from .health import ModelEvidenceHealth
from .participant_proxy import router
from .request_admission import RequestAdmission
from .stream_admission import StreamAdmission

app.add_middleware(ResponsesCapacityErrors)
app.add_middleware(ModelEvidenceHealth)
app.add_middleware(StreamAdmission)
app.add_middleware(RequestAdmission)
app.include_router(router)


def main():
    from .supervisor import bind_parent_lifetime

    bind_parent_lifetime()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    # Let the native CLI prepare its configuration; serve the actual owned app
    # object so worker imports cannot silently discard its middleware.
    run_server(
        args=["--config", args.config, "--skip_server_startup"], standalone_mode=False
    )
    family = socket.AF_INET6 if ":" in args.host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind((args.host, args.port))
        listener.listen(2048)
        # Sharing one inherited accept queue lets a busy worker accept a whole
        # connection burst. Independent SO_REUSEPORT sockets balance flows in
        # the kernel, rather than depending on which Python loop wakes first.
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=args.host,
                port=args.port,
                loop="uvloop",
                access_log=False,
                timeout_graceful_shutdown=30,
            )
        )
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
