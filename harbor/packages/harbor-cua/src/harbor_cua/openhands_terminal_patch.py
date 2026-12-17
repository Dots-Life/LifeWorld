"""Apply and verify the pinned SDK's CRLF prompt-boundary correction at install."""

import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sysconfig


def verify_or_apply(*, check=False):
    spec = json.loads(
        Path(__file__).with_name("openhands-terminal-patch.json").read_text()
    )
    if importlib.metadata.version("openhands-tools") != spec["upstream_version"]:
        raise RuntimeError("Unexpected OpenHands terminal package version")
    site = Path(sysconfig.get_path("purelib"))
    for relative, identity in spec["files"].items():
        path = site / relative
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if check:
            if digest != identity["after"]:
                raise RuntimeError(
                    "OpenHands terminal correction is missing or changed"
                )
            continue
        if digest == identity["after"]:
            continue  # Reinstalling the same verified correction is idempotent.
        if digest != identity["before"]:
            raise RuntimeError(
                "OpenHands terminal source differs from the pinned upstream"
            )
        for marker in ("CMD_OUTPUT_PS1_BEGIN", "CMD_OUTPUT_PS1_END"):
            old = f"data.rfind({marker})".encode()
            if data.count(old) != 1:
                raise RuntimeError("Unexpected terminal prompt boundary implementation")
            data = data.replace(old, f"data.rfind({marker}.strip())".encode())
        if hashlib.sha256(data).hexdigest() != identity["after"]:
            raise RuntimeError("OpenHands terminal correction digest mismatch")
        path.write_bytes(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    verify_or_apply(check=parser.parse_args().check)
