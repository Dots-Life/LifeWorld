"""Explicit real-guest HTTP idle/stream/CPU wait probe; no model or Trial."""

from __future__ import annotations

import argparse
import asyncio
from builtins import BaseExceptionGroup
import json
from pathlib import Path
import time

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest, PreparedGuest
from lifeworld.time_runtime.http_gateway import forward_http
from lifeworld.time_runtime.network import GatewayNetwork, GatewayPolicy, GatewayPort

PROGRAM = r"""
import http.client,json,os,select,socket,subprocess,sys,threading,time
print('READY',flush=True)
assert sys.stdin.readline()=='GO\n'
raw,proxy=int(sys.argv[1]),int(sys.argv[2])
for mode in (('browser_gateway',) if sys.argv[4]=='browser' else ('pooled_raw','pooled_gateway','polling_gateway','browser_gateway','stream_gateway','cpu_gateway')):
    print(json.dumps({'phase':'start','mode':mode}),flush=True)
    start=time.monotonic()
    conn=http.client.HTTPConnection('192.168.1.1',raw if mode=='pooled_raw' else proxy)
    if mode.startswith('pooled_'):
        conn.request('GET','/')
        assert conn.getresponse().read()==b'OK'
        # Ordinary Node/Chrome pools register their idle socket with epoll.
        sock=conn.sock
        done=threading.Event()
        def watch():
            if sock:
                select.select([sock],[],[],60)
        thread=threading.Thread(target=watch);thread.start()
        time.sleep(15)
        conn.close();thread.join()
    elif mode=='polling_gateway':
        # Same periodic page refresh as the task, alongside the main wait.
        deadline=time.monotonic()+float(sys.argv[3])
        while time.monotonic()<deadline:
            conn.request('GET','/')
            assert conn.getresponse().read()==b'OK'
            time.sleep(20)
    elif mode=='browser_gateway':
        browser=subprocess.Popen(['/usr/bin/chromium','--no-first-run','--no-default-browser-check',f'http://192.168.1.1:{proxy}/page'],env={**os.environ,'DISPLAY':':0','XAUTHORITY':'/home/user/.Xauthority'},stdout=open('/tmp/browser.log','w'),stderr=subprocess.STDOUT)
        attempts=0
        while True:
            attempts+=1
            if attempts%15==0:print(json.dumps({'phase':'snapshot','mode':mode,'sockets':subprocess.getoutput('ss -ntup'),'browser_log':open('/tmp/browser.log').read()[-3000:]}),flush=True)
            conn.request('GET','/ready')
            if conn.getresponse().read()==b'OK':break
            assert browser.poll() is None,open('/tmp/browser.log').read()
            time.sleep(1)
        for profile in ('default', 'no-compositing'):
            if profile=='no-compositing':
                subprocess.run(['xfconf-query','-c','xfwm4','-p','/general/use_compositing','-s','false'],check=True)
            print(json.dumps({'phase':'snapshot','mode':mode+':'+profile,'sockets':subprocess.getoutput('ss -ntup'),'processes':subprocess.getoutput('ps -eLo pid,tid,comm,time,wchan')}),flush=True)
            for repeat in range(3):
                name=mode+':'+profile+':'+str(repeat)
                print(json.dumps({'phase':'start','mode':name}),flush=True)
                start=time.monotonic()
                time.sleep(float(sys.argv[3]))
                print(json.dumps({'phase':'end','mode':name,'guest_sec':time.monotonic()-start}),flush=True)
            print(json.dumps({'phase':'snapshot','mode':mode+':'+profile,'processes':subprocess.getoutput('ps -eLo pid,tid,comm,time,wchan')}),flush=True)
        browser.terminate();browser.wait()
        conn.close()
        continue
    elif mode=='stream_gateway':
        conn.request('GET','/stream')
        assert conn.getresponse().read()==b'OK'
    else:
        conn.request('GET','/')
        assert conn.getresponse().read()==b'OK'
        until=time.process_time()+2
        while time.process_time()<until:pass
    conn.close()
    print(json.dumps({'phase':'end','mode':mode,'guest_sec':time.monotonic()-start}),flush=True)
"""


async def run(args):
    args.work.mkdir(parents=True, exist_ok=False)
    artifacts = {
        k: Artifact(Path(v["path"]), v["sha256"])
        for k, v in json.loads(args.artifacts.read_text()).items()
    }

    async def settle(cut, minimum):
        return cut

    async def next_event():
        return None

    calendar = Calendar(
        1790000000000000000,
        settle,
        next_event,
        participant_roles={1: "kernel", 2: "device", 3: "device"},
        world_resolution_ns=10**9,
    )
    network = (
        GatewayNetwork(GatewayPolicy("192.168.254.0/30", (GatewayPort("tcp", 80),)))
        if args.isolated_network
        else None
    )
    if network is not None:
        await network.start()
    guest = NativeGuest(
        await PreparedGuest.prepare(args.work / "guest", **artifacts),
        calendar,
        network=network,
    )
    handlers = set()
    page_requested = False

    async def product(reader, writer):
        nonlocal page_requested
        handlers.add(asyncio.current_task())
        try:
            while True:
                try:
                    header = await reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError:
                    return
                if b"/stream " in header:
                    await asyncio.sleep(2)
                if b"/page " in header:
                    page_requested = True
                body = (
                    b'<html><title>Application progress</title><p>Review in progress</p><script>setInterval(()=>fetch("/"),300000)</script></html>'
                    if b"/page " in header
                    else b"WAIT"
                    if b"/ready " in header and not page_requested
                    else b"OK"
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                await writer.drain()
                if b"connection: close" in header.lower():
                    return
        finally:
            writer.close()
            handlers.discard(asyncio.current_task())

    raw = await asyncio.start_server(product, "127.0.0.1", 0)

    async def relay(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            await forward_http(
                reader, writer, "127.0.0.1", raw.sockets[0].getsockname()[1]
            )
        except (TimeoutError, ConnectionError):
            pass  # Empty browser preconnections have no HTTP transaction.
        finally:
            writer.close()
            handlers.discard(asyncio.current_task())

    proxy = await asyncio.start_server(
        relay, network.policy.gateway if network else "127.0.0.1", 80 if network else 0
    )
    report = {"samples": [], "artifacts": json.loads(args.artifacts.read_text())}

    async def sample():
        while True:
            await asyncio.sleep(10)
            snapshot = {"host_ns": time.monotonic_ns(), "clock": calendar.diagnostics()}
            (args.work / "snapshot.json").write_text(
                json.dumps(snapshot, indent=2) + "\n"
            )
            report.setdefault("host_samples", []).append(snapshot)
            report["host_samples"] = report["host_samples"][-180:]

    sampler = asyncio.create_task(sample())
    primary_error = None
    try:
        async with asyncio.timeout(args.timeout):
            await guest.start(memory_mb=4096, bootstrap_timeout=600)
            process = await guest.open_native_process(
                [
                    "/usr/bin/python3",
                    "-u",
                    "-c",
                    PROGRAM.replace("192.168.1.1", network.policy.gateway)
                    if network
                    else PROGRAM,
                    str(raw.sockets[0].getsockname()[1]),
                    str(proxy.sockets[0].getsockname()[1]),
                    str(args.duration),
                    args.mode,
                ],
                {},
                "/home/user",
                episode_primary=True,
                log_dir=args.work / "streams",
            )
            ready = bytearray()
            while b"\n" not in ready:
                first = await process.receive()
                ready.extend(first.data)
                async with process.clock.operation("probe:ready:" + str(first.receipt)):
                    await process.acknowledge(first.receipt)
            assert ready == b"READY\n", ready
            async with process.clock.operation("probe:initial"):
                sent = await process.send(b"GO\n")
                await guest.complete_bootstrap(sent)
            pending = bytearray()
            started = 0
            ff = 0
            while True:
                chunk = await process.receive()
                if getattr(chunk, "kind", None) == "exit":
                    break
                pending.extend(chunk.data)
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    row = json.loads(line)
                    if row["phase"] == "snapshot":
                        row["clock"] = calendar.diagnostics()
                        report.setdefault("snapshots", []).append(row)
                        (args.work / "snapshot.json").write_text(
                            json.dumps(row, indent=2) + "\n"
                        )
                    elif row["phase"] == "start":
                        started = time.monotonic()
                        ff = calendar.fast_forward_ns
                    else:
                        row.update(
                            host_sec=time.monotonic() - started,
                            fast_forward_sec=(calendar.fast_forward_ns - ff) / 1e9,
                        )
                        report["samples"].append(row)
                        print(json.dumps(row), flush=True)
                async with process.clock.operation("probe:ack:" + str(chunk.receipt)):
                    await process.acknowledge(chunk.receipt)
                if chunk.eof:
                    break
            result = await process.wait_exit()
            assert result.returncode == 0, result
            assert len(report["samples"]) == (6 if args.mode == "browser" else 11)
            report["completed"] = True
            await process.close()
    except BaseException as error:
        primary_error = error
        report["error"] = {"type": type(error).__name__, "message": str(error)}
        raise
    finally:
        cleanup_errors = []

        async def cleanup(operation):
            try:
                await operation
            except BaseException as error:
                cleanup_errors.append(error)

        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        report["clock"] = calendar.diagnostics()
        if network is not None:
            await cleanup(network.evidence(args.work / "network.json"))
        await cleanup(guest.close())
        raw.close()
        proxy.close()
        await cleanup(raw.wait_closed())
        await cleanup(proxy.wait_closed())
        for task in tuple(handlers):
            task.cancel()
        for task in tuple(handlers):
            try:
                await task
            except asyncio.CancelledError:
                pass
            except BaseException as error:
                cleanup_errors.append(error)
        if cleanup_errors:
            report["cleanup_errors"] = [
                {"type": type(error).__name__, "message": str(error)}
                for error in cleanup_errors
            ]
        try:
            args.output.write_text(json.dumps(report, indent=2) + "\n")
        except BaseException as error:
            cleanup_errors.append(error)
        if cleanup_errors:
            if primary_error is not None:
                for error in cleanup_errors:
                    primary_error.add_note(
                        f"Probe cleanup failed: {type(error).__name__}: {error}"
                    )
            else:
                raise BaseExceptionGroup("Probe cleanup failed", cleanup_errors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration", type=float, default=3600)
    parser.add_argument("--isolated-network", action="store_true")
    parser.add_argument("--mode", choices=["all", "browser"], default="all")
    parser.add_argument("--timeout", type=float, default=1200)
    asyncio.run(run(parser.parse_args()))
