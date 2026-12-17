"""Explicit native PTY/pipe wait experiment; no model, credentials, or Trial."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest

PROGRAM = r"""
import json,os,pty,select,socket,subprocess,sys,threading,time
print('READY',flush=True)
assert sys.stdin.readline()=='GO\n'
duration=float(sys.argv[1])
for mode in ('sleep','pipe','pty_poll','pty_read','sdk_poll','settled_sleep','pty_cpu','pty_external'):
    print(json.dumps({'phase':'start','mode':mode}),flush=True)
    start=time.monotonic()
    if mode in ('sleep','settled_sleep'):
        time.sleep(duration)
    elif mode=='pipe':
        child=subprocess.Popen(['/bin/sh','-c',f'sleep {duration}; echo done'],stdout=subprocess.PIPE)
        assert child.communicate()[0]==b'done\n'
        assert child.returncode==0
    else:
        master,slave=pty.openpty()
        command=['/bin/sh','-c',f'sleep {duration}; echo done']
        if mode=='sdk_poll':
            command=['/bin/sh','-c',f'sleep {float(sys.argv[2])}; echo done']
        elif mode=='pty_cpu':
            command=[sys.executable,'-c','import time; end=time.process_time()+2\nwhile time.process_time()<end: pass\nprint("done")']
        elif mode=='pty_external':
            command=[sys.executable,'-c','import socket,sys; s=socket.create_connection(("192.168.1.1",int(sys.argv[1]))); assert s.recv(32)==b"done\\n"; print("done")',sys.argv[3]]
        child=subprocess.Popen(command,stdin=slave,stdout=slave,stderr=slave)
        os.close(slave)
        try:
            if mode=='pty_poll':
                poll=select.poll()
                poll.register(master,select.POLLIN)
                assert poll.poll()
            if mode=='sdk_poll':
                output=bytearray()
                finished=threading.Event()
                os.set_blocking(master,False)
                def reader():
                    while not finished.is_set():
                        if select.select([master],[],[],.1)[0]:
                            try:
                                output.extend(os.read(master,4096))
                            except OSError:
                                return
                thread=threading.Thread(target=reader)
                thread.start()
                while child.poll() is None:
                    time.sleep(.01)
                    time.sleep(.5)
                finished.set()
                thread.join()
                assert output==b'done\r\n',output
            else:
                assert os.read(master,1024)==b'done\r\n'
            assert child.wait()==0
        finally:
            os.close(master)
    print(json.dumps({'phase':'end','mode':mode,'guest_sec':time.monotonic()-start}),flush=True)
"""


async def run(args):
    inputs = json.loads(args.artifacts.read_text())
    artifacts = {
        name: Artifact(Path(row["path"]), row["sha256"]) for name, row in inputs.items()
    }
    args.work.mkdir(parents=True, exist_ok=False)

    async def settle(cut, minimum):
        return cut

    async def next_event():
        return None

    calendar = Calendar(
        1_790_000_000_000_000_000,
        settle,
        next_event,
        participant_roles={1: "kernel", 2: "device", 3: "device"},
        world_resolution_ns=1_000_000_000,
    )
    guest = NativeGuest(
        await PreparedGuest.prepare(args.work / "guest", **artifacts), calendar
    )
    report = {"scope": __doc__, "artifacts": inputs, "samples": []}

    async def delayed_external(reader, writer):
        # An actual host-owned wait, deliberately outside the World calendar.
        await asyncio.sleep(2)
        writer.write(b"done\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    external = await asyncio.start_server(delayed_external, "127.0.0.1", 0)
    port = external.sockets[0].getsockname()[1]
    started = time.monotonic()
    phase_started = None
    initial_ff = 0
    try:
        async with asyncio.timeout(args.timeout):
            await guest.start(memory_mb=4096, bootstrap_timeout=180)
            process = await guest.open_native_process(
                [
                    "/usr/bin/python3",
                    "-u",
                    "-c",
                    PROGRAM,
                    str(args.duration),
                    str(args.long_duration),
                    str(port),
                ],
                {},
                "/home/user",
                episode_primary=True,
                log_dir=args.work / "streams",
            )
            ready = bytearray()
            while b"\n" not in ready:
                first = await process.receive()
                assert getattr(first, "kind", None) != "exit" and not first.eof
                ready.extend(first.data)
                async with process.clock.operation("probe:ready:" + str(first.receipt)):
                    await process.acknowledge(first.receipt)
            assert ready == b"READY\n"
            async with process.clock.operation("probe:start"):
                sent = await process.send(b"GO\n")
                await guest.complete_bootstrap(sent)
            pending = bytearray()
            while True:
                chunk = await process.receive()
                if getattr(chunk, "kind", None) == "exit":
                    break
                pending.extend(chunk.data)
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    row = json.loads(line)
                    if row["phase"] == "start":
                        phase_started = time.monotonic()
                        initial_ff = calendar.fast_forward_ns
                    else:
                        row["host_sec"] = time.monotonic() - phase_started
                        row["fast_forward_sec"] = (
                            calendar.fast_forward_ns - initial_ff
                        ) / 1e9
                        report["samples"].append(row)
                        print(json.dumps(row), flush=True)
                async with process.clock.operation("probe:ack:" + str(chunk.receipt)):
                    await process.acknowledge(chunk.receipt)
                if chunk.eof:
                    break
            result = await process.wait_exit()
            assert result.returncode == 0 and len(report["samples"]) == 8
            await process.close()
            samples = {row["mode"]: row for row in report["samples"]}
            for mode in ("pty_poll", "pty_read", "sdk_poll", "settled_sleep"):
                assert (
                    samples[mode]["fast_forward_sec"] > samples[mode]["guest_sec"] * 0.8
                ), mode
            for mode in ("pty_cpu", "pty_external"):
                assert samples[mode]["host_sec"] >= 1.8, mode
                assert samples[mode]["fast_forward_sec"] < 0.2, mode
            report["completed"] = True
    finally:
        report["host_sec"] = time.monotonic() - started
        report["clock"] = calendar.diagnostics()
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        await guest.close()
        external.close()
        await external.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration", type=float, default=15)
    parser.add_argument("--long-duration", type=float, default=600)
    parser.add_argument("--timeout", type=float, default=240)
    asyncio.run(run(parser.parse_args()))
