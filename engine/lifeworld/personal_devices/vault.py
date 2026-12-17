"""Private credential owner. Values never enter model views or World evidence."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
from functools import wraps
from threading import RLock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return call


class CredentialVault:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self._lock = RLock()
        self._transaction_created = None

    def transaction_checkpoint(self):
        self._lock.acquire()
        if self._transaction_created is not None:
            self._lock.release()
            raise RuntimeError("nested credential transaction")
        self._transaction_created = []

        def restore():
            for path in reversed(self._transaction_created):
                path.unlink()

        def release():
            self._transaction_created = None
            self._lock.release()

        return restore, release

    def _path(self, owner: str, name: str) -> Path:
        if not owner or not name:
            raise ValueError("credential owner and name are required")
        identity = hashlib.sha256(json.dumps([owner, name]).encode()).hexdigest()
        return self.root / identity

    @locked
    def contains(self, owner: str, name: str) -> bool:
        return self._path(owner, name).is_file()

    @locked
    def provision(self, owner: str, name: str, value: bytes) -> None:
        path = self._path(owner, name)
        # Provisioning is an explicit build/device-registration lifecycle. An
        # existing identity must never silently receive a different credential.
        if path.exists():
            if path.read_bytes() != value:
                raise ValueError("credential already exists with different material")
            return
        descriptor, temporary = tempfile.mkstemp(dir=self.root, prefix=".provision-")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path)
            if self._transaction_created is not None:
                self._transaction_created.append(path)
            directory = os.open(self.root, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)

    @locked
    def read(self, owner: str, name: str) -> bytes:
        try:
            return self._path(owner, name).read_bytes()
        except FileNotFoundError:
            raise PermissionError(
                "the user device does not possess this credential"
            ) from None

    def register_signing_identity(self, owner: str) -> str:
        if not self.contains(owner, "signing-key"):
            key = Ed25519PrivateKey.generate()
            self.provision(
                owner,
                "signing-key",
                key.private_bytes(
                    serialization.Encoding.Raw,
                    serialization.PrivateFormat.Raw,
                    serialization.NoEncryption(),
                ),
            )
        return self.public_key(owner)

    def public_key(self, owner: str) -> str:
        return base64.b64encode(
            self.signing_key(owner)
            .public_key()
            .public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )
        ).decode("ascii")

    def signing_key(self, owner: str) -> Ed25519PrivateKey:
        return Ed25519PrivateKey.from_private_bytes(self.read(owner, "signing-key"))
