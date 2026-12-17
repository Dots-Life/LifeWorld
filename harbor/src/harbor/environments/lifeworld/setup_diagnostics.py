"""Bounded, controller-owned evidence captured before a failed guest is removed."""

import asyncio
import base64
import json
import traceback

_CAPTURE_TIMEOUT_SEC = 25


async def capture_setup_failure(environment, error):
    await capture_native_state(
        environment, "native-setup-failure", error=error, interactive=True
    )


async def capture_runtime_terminal(environment):
    # A terminal/faulted guest must not execute screenshot or shell work. The
    # status endpoint and fixed host logs remain available outside the guest.
    return await capture_native_state(environment, "native-runtime-terminal")


async def capture_native_state(environment, name, *, error=None, interactive=False):
    paths = getattr(environment, "trial_paths", None)
    if paths is None:
        return
    directory = paths.trial_dir / name
    await asyncio.to_thread(directory.mkdir, mode=0o700, exist_ok=True)
    if error is not None:
        await asyncio.to_thread(
            (directory / "exception.txt").write_text,
            "".join(traceback.format_exception(error)),
        )
    outcomes = {}
    native_status = None

    async def capture(name, operation):
        nonlocal native_status
        operation_task = asyncio.ensure_future(operation())

        def consume_result(completed):
            if not completed.cancelled():
                completed.exception()

        try:
            # The native mutation client deliberately lets accepted mutations
            # finish after caller cancellation. Diagnostics must nevertheless
            # remain bounded when the bridge leaves one of those mutations 202.
            value = await asyncio.wait_for(
                asyncio.shield(operation_task), timeout=_CAPTURE_TIMEOUT_SEC
            )
            if name == "native-status.json":
                native_status = value
            outcomes[name] = {"status": "captured"}
            if isinstance(value, bytes):
                await asyncio.to_thread((directory / name).write_bytes, value)
            else:
                await asyncio.to_thread(
                    (directory / name).write_text, json.dumps(value, indent=2) + "\n"
                )
        except Exception as failure:
            outcomes[name] = {
                "status": "unavailable",
                "error": type(failure).__name__,
            }
        finally:
            if not operation_task.done():
                operation_task.cancel()
            operation_task.add_done_callback(consume_result)

    async def desktop():
        value = await environment._cua.command(
            "screenshot", {}, timeout_sec=15, retry_transport=False
        )
        return base64.b64decode(value["image_data"], validate=True)

    async def browser():
        value = await environment.exec(
            "tail -c 16384 /home/user/.cache/browser-start.log; "
            "xdotool search --onlyvisible --name '.*' getwindowname %@",
            timeout_sec=15,
        )
        return {
            "return_code": value.return_code,
            "stdout": value.stdout,
            "stderr": value.stderr,
        }

    async with asyncio.TaskGroup() as group:
        engine = getattr(environment, "_engine", None)
        if error is not None and engine is not None and engine.started:

            async def engine_log():
                return (await engine.read_logs())[-128 * 1024 :]

            async def gateway_log():
                return (await engine.read_logs(container="gateway"))[-64 * 1024 :]

            group.create_task(capture("engine-log.json", engine_log))
            group.create_task(capture("gateway-log.json", gateway_log))
        native = getattr(environment, "_native", None)
        carrier = environment._native_carrier
        # Startup can fail before start() returns the client to the environment.
        # Its private status still belongs to the same launched carrier.
        status_client = native or getattr(carrier, "client", None)
        if status_client is not None:
            group.create_task(capture("native-status.json", status_client.status))
        causes = [error] if error is not None else []
        visited = set()
        log_id = None
        while causes:
            cause = causes.pop()
            if id(cause) in visited:
                continue
            visited.add(id(cause))
            log_id = getattr(cause, "native_log_id", None)
            if log_id:
                break
            if cause.__cause__ is not None:
                causes.append(cause.__cause__)
            if isinstance(cause, BaseExceptionGroup):
                causes.extend(cause.exceptions)
        if native is not None and log_id:
            for stream in ("stdout.txt", "stderr.txt"):

                async def read_stream(stream=stream):
                    return await native.read_evidence(log_id, stream)

                group.create_task(capture("failed-command-" + stream, read_stream))
        if native is not None and interactive:
            group.create_task(capture("browser.json", browser))
            group.create_task(capture("desktop.png", desktop))
        if carrier is not None and carrier.launched:
            group.create_task(capture("host-logs.json", carrier.diagnostic_logs))
    await asyncio.to_thread(
        (directory / "capture.json").write_text, json.dumps(outcomes, indent=2) + "\n"
    )
    return native_status
