"""Ordinary guest programs for isolated timer/FD/external-operation checks."""

import json
import os
import select
import socket
import sys
import time
import urllib.request

port, scenario = int(sys.argv[1]), sys.argv[2]
base = "http://192.168.1.1:" + str(port)


def inbox():
    with urllib.request.urlopen(base + "/mail", timeout=2) as response:
        return json.load(response)


def emit(**record):
    print("NETWORK " + json.dumps(record), flush=True)


start = time.monotonic_ns()
if scenario == "polling":
    for index in range(1, 4):
        time.sleep(max(0, (start + index * 60_000_000_000 - time.monotonic_ns()) / 1e9))
        data = inbox()
        assert bool(data["messages"]) == (index == 3), data
        emit(case="mail_poll", index=index, guest_sec=time.monotonic(), **data)
elif scenario == "sleep":
    time.sleep(600)
    # Python 3.10 uses select(): Linux may coalesce long waits by 100ms.
    # Check no early return while retaining ordinary kernel timer slack.
    woke = time.monotonic_ns() - start
    assert 600_000_000_000 <= woke < 600_500_000_000, woke
    data = inbox()
    assert len(data["messages"]) == 1, data
    emit(case="sleep600_mail180", elapsed_ns=woke, **data)
elif scenario == "pipe":
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(reader)
        time.sleep(240)
        data = inbox()
        assert len(data["messages"]) == 1, data
        os.write(writer, json.dumps(data).encode())
        os.close(writer)
        os._exit(0)
    os.close(writer)
    epoll = select.epoll()
    epoll.register(reader, select.EPOLLIN)
    ready = epoll.poll(600)
    elapsed = time.monotonic_ns() - start
    assert ready and 240_000_000_000 <= elapsed < 240_500_000_000, (ready, elapsed)
    data = json.loads(os.read(reader, 65536))
    assert os.waitpid(child, 0)[1] == 0
    emit(case="epoll_pipe_agent_poll240_mail180", elapsed_ns=elapsed, **data)
elif scenario == "external":
    connection = socket.create_connection(("192.168.1.1", port), timeout=2)
    connection.sendall(
        b"GET /compute HTTP/1.1\r\nHost: host-operation.test\r\nConnection: keep-alive\r\n\r\n"
    )
    response = connection.makefile("rb")
    assert response.readline().startswith(b"HTTP/1.1 200")
    length = None
    while True:
        line = response.readline()
        if line == b"\r\n":
            break
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    data = json.loads(response.read(length))
    response_elapsed = time.monotonic_ns() - start
    assert response_elapsed < 2_000_000_000, response_elapsed
    # An established socket stays open, but is not a source of this sleep.
    # Holding time until FIN would incorrectly turn this into a 600s real wait.
    sleep_start = time.monotonic_ns()
    time.sleep(600)
    idle_elapsed = time.monotonic_ns() - sleep_start
    assert 600_000_000_000 <= idle_elapsed < 600_500_000_000, idle_elapsed
    assert connection.fileno() >= 0
    emit(
        case="external_response_then_idle_open_socket",
        response_elapsed_ns=response_elapsed,
        idle_elapsed_ns=idle_elapsed,
        **data,
    )
    response.close()
    connection.close()
elif scenario == "mixed":
    # New TCP/UDP sockets rebuild slirp's FD indexes while datagram readiness
    # is queued. Each payload must return to its own socket, without blocking
    # the one network device thread on another socket's stale readiness bit.
    count = 0
    for iteration in range(40):
        sockets = []
        try:
            for index in range(8):
                connection = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                connection.settimeout(2)
                payload = f"{iteration}:{index}".encode()
                connection.sendto(payload, ("192.168.1.1", port))
                sockets.append((connection, payload))
            inbox()
            for connection, payload in reversed(sockets):
                assert connection.recv(100) == payload
                count += 1
        finally:
            for connection, _ in sockets:
                connection.close()
    emit(case="mixed_udp_tcp_fd_churn", datagrams=count, tcp_requests=40)
else:
    raise ValueError("unknown explicit fixture scenario")
