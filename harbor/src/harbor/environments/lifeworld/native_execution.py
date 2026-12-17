"""One ordinary guest command with a real host budget and native receipts."""

import asyncio

from harbor.environments.base import ExecResult


async def execute(
    client,
    command,
    *,
    cwd,
    env,
    timeout,
    unrestricted_work=False,
    stdin=None,
    on_started=None,
    on_finished=None,
):
    """``stdin`` bytes are written once and closed; they are not recorded in
    the process evidence (only stdout/stderr are), so secrets travel there."""
    if stdin is not None and (type(stdin) is not bytes or not stdin):
        raise ValueError("native command stdin must be nonempty bytes")
    output = bytearray()
    process = None
    primary_error = None
    result = None
    try:
        async with asyncio.timeout(timeout):
            process = await client.open_native_process(
                ["/bin/bash", "-lc", command],
                env,
                cwd,
                process_user="user",
                unrestricted_work=unrestricted_work,
            )
            if callable(on_started):
                on_started(process.pid)
            if stdin is not None:
                await process.send(stdin)
                await process.end_input()
            while True:
                # The daemon owns original ACKs and their native cuts. Borrow
                # its bounded output lease instead of admitting a new World
                # operation and making four network round trips for each frame.
                batch = await process.receive_batch()
                exited = None
                eof = False
                try:
                    for chunk in batch.outputs:
                        if getattr(chunk, "kind", None) == "exit":
                            exited = chunk
                            break
                        if len(output) + len(chunk.data) > 64 * 1024 * 1024:
                            raise ValueError(
                                "native command exceeded its output buffer"
                            )
                        output.extend(chunk.data)
                        eof = chunk.eof
                finally:
                    if batch.lease_id is not None:
                        await process.release_batch(batch.lease_id)
                if exited is not None:
                    break
                if eof:
                    exited = await process.wait_exit()
                    break
        error = await client.read_evidence(process.log_id, "stderr.txt")
        result = ExecResult(
            stdout=output.decode(errors="replace"),
            stderr=error.decode(errors="replace"),
            return_code=exited.returncode,
        )
    except BaseException as error:
        # The controller can read this evidence without issuing another guest
        # command against the same stuck X server or terminal transport.
        if process is not None:
            setattr(error, "native_log_id", process.log_id)
        primary_error = error
    if process is not None:
        try:
            # A child exit can precede stdout EOF when a descendant holds its
            # pipe. Retire every owned command, including successful setup,
            # so late output/EOF is persisted and returned by ProcessChannel.
            # close() uses the actual exit receipt and does not await that EOF
            # or kill already-independent descendants after successful exit.
            await asyncio.wait_for(
                asyncio.shield(process.close(force=primary_error is not None)),
                timeout=30,
            )
        except BaseException as close_error:
            if primary_error is None:
                raise
            setattr(primary_error, "native_cleanup_error", close_error)
        finally:
            if callable(on_finished):
                on_finished(process.pid)
    if primary_error is not None:
        raise primary_error
    assert result is not None
    return result
