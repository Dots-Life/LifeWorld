import asyncio
import json
import time
import argparse
from pathlib import Path
from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest

PROGRAM = r"""
import os,socket,select,signal,time,json,sys
print('READY',flush=True)
assert sys.stdin.readline()=='GO\n'
port=int(sys.argv[1])
def emit(**k):print(json.dumps(k),flush=True)
def start(mode):emit(phase='start',mode=mode)
def end(mode,t):emit(phase='end',mode=mode,guest_sec=time.monotonic()-t)
for mode in ('timer','external_then_timer','peer_close_then_timer','killed_waiter_then_timer','idle_socket_timer'):
 start(mode);t=time.monotonic()
 if mode=='timer':time.sleep(600)
 elif mode=='killed_waiter_then_timer':
  pid=os.fork()
  if pid==0:
   s=socket.create_connection(('192.168.1.1',port));s.sendall(b'kill\n');s.recv(1);os._exit(2)
  time.sleep(1);os.kill(pid,signal.SIGTERM);os.waitpid(pid,0);time.sleep(600)
 else:
  s=socket.create_connection(('192.168.1.1',port));s.sendall((mode+'\n').encode())
  if mode=='idle_socket_timer':
   assert s.recv(1)==b'X';time.sleep(600)
  else:
   before=time.monotonic();ready=select.select([s],[],[],600)[0];assert ready
   result=s.recv(1)
   assert (result==b'X') if mode=='external_then_timer' else (result==b'')
   emit(phase='io',mode=mode,guest_io_sec=time.monotonic()-before)
   s.close();time.sleep(600)
  s.close()
 end(mode,t)
"""


def validate_samples(rows):
    completed = [r for r in rows if r["phase"] == "end"]
    expected = {
        "timer",
        "external_then_timer",
        "peer_close_then_timer",
        "killed_waiter_then_timer",
        "idle_socket_timer",
    }
    assert len(completed) == 5 and {r["mode"] for r in completed} == expected, rows
    # This is an eligibility/release probe, not a throughput benchmark. The
    # fast-forward counter excludes host elapsed time: a valid 45x 600s wait
    # contributes about 586.7s, so the old >590s check rejected supported speed.
    # Allow ordinary boot/desktop activity within 10% of this 600s sample while
    # requiring that the large majority of every timer wait actually fast-forward.
    for r in completed:
        assert r["guest_sec"] >= 600, r
        assert 540 <= r["fast_forward_sec"] <= r["guest_sec"] + 0.5, r
        if r["mode"] == "killed_waiter_then_timer":
            assert r["host_sec"] >= 0.5, r
    io = [r for r in rows if r["phase"] == "io"]
    assert {r["mode"] for r in io} == {
        "external_then_timer",
        "peer_close_then_timer",
    }, rows
    for r in io:
        assert (
            1.5 < r["guest_io_sec"] < 5
            and 1.5 < r["host_sec"] < 5
            and r["fast_forward_sec"] < 1
        ), r
    return {r["mode"]: r["guest_sec"] / r["host_sec"] for r in completed}


async def main(a):
    root = Path(a.work)
    root.mkdir(parents=True, exist_ok=False)
    raw = json.loads(Path(a.artifacts).read_text())
    arts = {k: Artifact(Path(v["path"]), v["sha256"]) for k, v in raw.items()}

    async def settle(cut, minimum):
        return cut

    async def nxt():
        return None

    cal = Calendar(
        1790000000000000000,
        settle,
        nxt,
        participant_roles={1: "kernel", 2: "device", 3: "device"},
        world_resolution_ns=10**9,
    )
    handlers = set()
    serverevents = []

    async def serve(r, w):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            mode = (await r.readline()).decode().strip()
            serverevents.append(
                {
                    "mode": mode,
                    "event": "request",
                    "host": time.monotonic(),
                    "clock": cal.diagnostics(),
                }
            )
            if mode in ("external_then_timer", "peer_close_then_timer"):
                await asyncio.sleep(2)
            if mode not in ("peer_close_then_timer", "kill"):
                w.write(b"X")
                await w.drain()
            if mode in ("kill", "idle_socket_timer"):
                await r.read()
            serverevents.append(
                {
                    "mode": mode,
                    "event": "finish",
                    "host": time.monotonic(),
                    "clock": cal.diagnostics(),
                }
            )
        finally:
            w.close()
            await w.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    guest = NativeGuest(await PreparedGuest.prepare(root / "guest", **arts), cal)
    rows = []
    report = {"artifacts": raw, "samples": rows, "server": serverevents}
    proc = None
    try:
        async with asyncio.timeout(300):
            await guest.start(memory_mb=2048, bootstrap_timeout=180)
            proc = await guest.open_native_process(
                [
                    "/usr/bin/python3",
                    "-u",
                    "-c",
                    PROGRAM,
                    str(server.sockets[0].getsockname()[1]),
                ],
                {},
                "/home/user",
                episode_primary=True,
                log_dir=root / "streams",
            )
            buf = b""
            while b"\n" not in buf:
                c = await proc.receive()
                buf += c.data
                async with proc.clock.operation("ready:" + str(c.receipt)):
                    await proc.acknowledge(c.receipt)
            assert buf == b"READY\n", buf
            async with proc.clock.operation("start"):
                sent = await proc.send(b"GO\n")
                await guest.complete_bootstrap(sent)
            buf = b""
            began = None
            ff = None
            while True:
                c = await proc.receive()
                if getattr(c, "kind", None) == "exit":
                    break
                buf += c.data
                while b"\n" in buf:
                    line, _, buf = buf.partition(b"\n")
                    row = json.loads(line)
                    if row["phase"] == "start":
                        began = time.monotonic()
                        ff = cal.fast_forward_ns
                    else:
                        row.update(
                            host_sec=time.monotonic() - began,
                            fast_forward_sec=(cal.fast_forward_ns - ff) / 1e9,
                        )
                        rows.append(row)
                        print(json.dumps(row), flush=True)
                async with proc.clock.operation("ack:" + str(c.receipt)):
                    await proc.acknowledge(c.receipt)
                if c.eof:
                    break
            exit = await proc.wait_exit()
            assert exit.returncode == 0, exit
            report["observed_world_to_host_ratios"] = validate_samples(rows)
            report["validation_scope"] = (
                "Native timer eligibility and blocker release; no production throughput claim"
            )
            report["passed"] = True
    finally:
        if proc:
            await proc.close()
        await guest.close()
        server.close()
        await server.wait_closed()
        for t in tuple(handlers):
            t.cancel()
        if handlers:
            await asyncio.gather(*tuple(handlers), return_exceptions=True)
        report["clock"] = cal.diagnostics()
        (root / "report.json").write_text(json.dumps(report, indent=2))
        print(
            json.dumps(
                {
                    "passed": report.get("passed", False),
                    "report": str(root / "report.json"),
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--artifacts", required=True)
    p.add_argument("--work", required=True)
    asyncio.run(main(p.parse_args()))
