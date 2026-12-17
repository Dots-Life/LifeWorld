"""Private image acceptance rejects missing, mutable and substituted software."""

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "lifeworld/time_runtime"
spec = importlib.util.spec_from_file_location(
    "guest_software", RUNTIME / "guest_software.py"
)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
session_spec = importlib.util.spec_from_file_location(
    "guest_session", RUNTIME / "guest_session.py"
)
assert session_spec and session_spec.loader
session = importlib.util.module_from_spec(session_spec)
session_spec.loader.exec_module(session)
sys.modules.setdefault("guest_session", session)
spec.loader.exec_module(module)


@pytest.fixture
def installation(monkeypatch):
    if os.geteuid() != 0:
        pytest.skip("image ownership acceptance requires root")
    import hashlib

    with tempfile.TemporaryDirectory(dir="/root") as directory:
        root = Path(directory)
        private = root / "inventory"
        private.mkdir(mode=0o700)
        inventory = private / "installed.json"
        binary = root / "ffmpeg"
        binary.write_bytes(b"actual executable contents")
        binary.chmod(0o755)
        required = {
            "package_id": "ffmpeg",
            "release_id": "test-4.4.2",
            "version": "4.4.2",
            "manifest_sha256": "a" * 64,
            "commands": {"ffmpeg": "/usr/bin/ffmpeg"},
        }
        actual = {
            **required,
            "executable_sha256": {
                "ffmpeg": hashlib.sha256(binary.read_bytes()).hexdigest()
            },
            "capability_probe": {
                "cpu_file_probe": "passed",
                "version_output": "ffmpeg version 4.4.2",
            },
        }
        receipt = {
            "schema_id": "lifeworld.native-software-installation",
            "engine_version": "lifeworld-v2.7",
            "packages": [actual],
        }
        inventory.write_text(json.dumps(receipt))
        inventory.chmod(0o400)
        monkeypatch.setattr(module, "INVENTORY", inventory)
        monkeypatch.setattr(
            module, "pathlib", SimpleNamespace(Path=lambda path: binary)
        )
        commands = []

        def run(argv, **kwargs):
            commands.append(argv)
            return SimpleNamespace(stdout="ffmpeg version 4.4.2\n")

        monkeypatch.setattr(module.subprocess, "run", run)
        yield SimpleNamespace(
            required=required,
            receipt=receipt,
            inventory=inventory,
            binary=binary,
            commands=commands,
        )


def test_private_receipt_and_real_digest_bind_acceptance(installation):
    value = installation
    assert module.verify([value.required]) == {
        "verified": [
            {
                key: value.required[key]
                for key in ("package_id", "release_id", "version", "manifest_sha256")
            }
        ]
    }
    argv = value.commands[0]
    assert argv[3:] == ["1000", "1000", "desktop", "/usr/bin/ffmpeg", "-version"]


@pytest.mark.parametrize(
    "tamper",
    [
        "missing",
        "public",
        "different-manifest",
        "different-binary",
        "unaccepted-probe",
        "different-version",
    ],
)
def test_tampering_never_accepts_the_task(installation, monkeypatch, tamper):
    value = installation
    if tamper == "missing":
        value.inventory.unlink()
    elif tamper == "public":
        value.inventory.chmod(0o444)
    elif tamper == "different-manifest":
        value.receipt["packages"][0]["manifest_sha256"] = "b" * 64
    elif tamper == "different-binary":
        value.binary.write_bytes(b"substituted")
    elif tamper == "unaccepted-probe":
        value.receipt["packages"][0]["capability_probe"]["cpu_file_probe"] = "failed"
    else:
        monkeypatch.setattr(
            module.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(stdout="ffmpeg version 9.9\n"),
        )
    if tamper not in {"missing", "public", "different-binary", "different-version"}:
        value.inventory.chmod(0o600)
        value.inventory.write_text(json.dumps(value.receipt))
        value.inventory.chmod(0o400)
    with pytest.raises((ValueError, FileNotFoundError)):
        module.verify([value.required])


def test_empty_requirements_need_no_receipt(monkeypatch):
    monkeypatch.setattr(
        module, "INVENTORY", Path("/nonexistent/private/installed.json")
    )
    assert module.verify([]) == {"verified": []}
