"""Register a component with the private platform service owner."""

import argparse
import json
import os
from pathlib import Path
import socket


def register(name, command, log):
    request = {
        "name": name,
        "command": command,
        "cwd": os.getcwd(),
        "environment": dict(os.environ),
        "log": str(Path(log).absolute()),
    }
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(30)
        connection.connect(os.environ["LIFEWORLD_PLATFORM_SERVICE_SOCKET"])
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as stream:
            reply = json.loads(stream.readline(65536))
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["pid"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    print(register(args.name, command, args.log))


if __name__ == "__main__":
    main()
