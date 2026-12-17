"""Preserve model serialization capabilities and reasoning across tool actions."""

import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sysconfig


def verify_or_apply(*, check=False):
    spec = json.loads(
        Path(__file__).with_name("openhands-model-patch.json").read_text()
    )
    if importlib.metadata.version("openhands-sdk") != spec["upstream_version"]:
        raise RuntimeError("Unexpected OpenHands SDK version")
    site = Path(sysconfig.get_path("purelib"))
    updates = []
    for relative, identity in spec["files"].items():
        path = site / relative
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest == identity["after"]:
            continue
        if check or digest != identity["before"]:
            raise RuntimeError("OpenHands model correction missing or changed")
        for replacement in identity["replacements"]:
            before = replacement["before"].encode()
            if data.count(before) != replacement["count"]:
                raise RuntimeError("Unexpected OpenHands model implementation")
            data = data.replace(before, replacement["after"].encode())
        if hashlib.sha256(data).hexdigest() != identity["after"]:
            raise RuntimeError("OpenHands model correction digest mismatch")
        updates.append((path, data))
    for path, data in updates:
        path.write_bytes(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    verify_or_apply(check=parser.parse_args().check)
