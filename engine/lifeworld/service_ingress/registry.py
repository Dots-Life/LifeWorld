"""Durable grants owned by the existing trial lifecycle, never by the guest.

The controller and gateway share a private local directory. There is deliberately
no registration HTTP API. Each scope is published once, expires, and is revoked
by normal teardown or the existing abandoned-trial recovery operation.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from lifeworld.time_runtime.upstream import FixedUpstream

SCOPES = frozenset({"artifacts", "models", "products", "time"})
TOKEN_HEADER = "X-LifeWorld-Route-Key"
_ID = re.compile(r"[a-f0-9]{64}")


def run_key(session_id):
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("ingress requires the owning session identity")
    return hashlib.sha256(session_id.encode()).hexdigest()


class Registry:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.stat().st_mode & 0o077:
            raise ValueError("runtime ingress registry must be controller-only")

    def path(self, run, scope):
        if not _ID.fullmatch(run) or scope not in SCOPES:
            raise ValueError("invalid runtime route")
        return self.root / (run + "." + scope + ".json")

    def register(self, session_id, scope, *, url, lifetime_sec, hosts=()):
        if type(lifetime_sec) is not int or not 1 <= lifetime_sec <= 604800:
            raise ValueError("runtime grant lifetime must be 1..604800 seconds")
        FixedUpstream(url, host_mode="upstream", headers={}, forward_product_host=False)
        if any(
            not isinstance(host, str) or not re.fullmatch(r"[a-z0-9.-]+", host)
            for host in hosts
        ):
            raise ValueError("invalid compiled product host")
        token = secrets.token_urlsafe(32)
        value = {
            "session_id": session_id,
            "scope": scope,
            "url": url,
            "hosts": sorted(set(hosts)),
            "expires_at": time.time() + lifetime_sec,
            "token_digest": hashlib.sha256(token.encode()).hexdigest(),
        }
        path = self.path(run_key(session_id), scope)
        temporary = self.root / (".publish-" + secrets.token_hex(16))
        try:
            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(value, stream)
                stream.flush()
                os.fsync(stream.fileno())
            # Never replace another grant, including a previous run's grant.
            os.link(temporary, path)
            self._sync()
        finally:
            temporary.unlink(missing_ok=True)
        return {
            "url_path": f"/runs/{run_key(session_id)}/{scope}",
            "headers": {TOKEN_HEADER: token},
        }

    def load(self, run, scope):
        # CPFS readers can otherwise observe the replaced file during renewal
        # and reject a still-valid grant. Readers share the writer's lock.
        with self._control_lock(shared=True):
            return self._load(run, scope)

    def _load(self, run, scope):
        path = self.path(run, scope)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
                or info.st_size > 16384
            ):
                raise ValueError("invalid private route record")
            value = json.load(stream)
        if (
            set(value)
            != {"session_id", "scope", "url", "hosts", "expires_at", "token_digest"}
            or run_key(value["session_id"]) != run
            or value["scope"] != scope
            or value["expires_at"] <= time.time()
        ):
            raise ValueError("invalid or expired runtime route")
        return value

    def revoke(self, session_id):
        import fcntl

        run = run_key(session_id)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            for scope in SCOPES:
                self.path(run, scope).unlink(missing_ok=True)
            (self.root / (run + ".execution.json")).unlink(missing_ok=True)
            self._sync()
        finally:
            os.close(fd)

    @contextmanager
    def _control_lock(self, *, shared=False):
        import fcntl

        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def bind_execution(self, workspace_id, run_id, *, token, lifetime_sec):
        with self._control_lock():
            return self._bind_execution(
                workspace_id, run_id, token=token, lifetime_sec=lifetime_sec
            )

    def _bind_execution(self, workspace_id, run_id, *, token, lifetime_sec):
        if (
            not re.fullmatch(r"run-[a-f0-9]{32}", run_id)
            or type(lifetime_sec) is not int
            or not 1 <= lifetime_sec <= 604800
        ):
            raise ValueError("workspace model execution needs a bounded Run identity")
        self._load(run_key(workspace_id), "models")
        value = {
            "workspace_id": workspace_id,
            "run_id": run_id,
            "token_digest": hashlib.sha256(token.encode()).hexdigest(),
            "expires_at": time.time() + lifetime_sec,
        }
        path = self.root / (run_key(workspace_id) + ".execution.json")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        self._sync()

    def execution_allows(self, workspace_id, run_id, token_digest):
        path = self.root / (run_key(workspace_id) + ".execution.json")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_mode & 0o077
                    or info.st_size > 16384
                ):
                    return False
                value = json.load(stream)
            return (
                value.get("workspace_id") == workspace_id
                and value.get("run_id") == run_id
                and value.get("token_digest") == token_digest
                and value.get("expires_at", 0) > time.time()
            )
        except (OSError, ValueError, TypeError):
            return False

    def release_execution(self, workspace_id, run_id):
        with self._control_lock():
            return self._release_execution(workspace_id, run_id)

    def _release_execution(self, workspace_id, run_id):
        path = self.root / (run_key(workspace_id) + ".execution.json")
        if not path.exists():
            return None
        value = json.loads(path.read_text())
        if value["workspace_id"] != workspace_id or value["run_id"] != run_id:
            raise ValueError("cannot revoke another Workspace execution")
        path.unlink()
        self._sync()
        return value["token_digest"]

    def renew_execution(self, workspace_id, run_id, *, lifetime_sec):
        """Extend the current Run's model authority without changing its token."""
        if type(lifetime_sec) is not int or not 60 <= lifetime_sec <= 604800:
            raise ValueError("workspace execution renewal requires bounded retention")
        with self._control_lock():
            path = self.root / (run_key(workspace_id) + ".execution.json")
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                # A retention tick may race a Run that has just completed.
                return None
            with os.fdopen(fd) as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_mode & 0o077
                    or info.st_size > 16384
                ):
                    raise ValueError("invalid private workspace execution record")
                value = json.load(stream)
            if (
                value.get("workspace_id") != workspace_id
                or value.get("run_id") != run_id
            ):
                raise ValueError("cannot renew another Workspace execution")
            requested_expiry = time.time() + lifetime_sec
            if value.get("expires_at", 0) >= requested_expiry:
                return value["expires_at"]
            value["expires_at"] = requested_expiry
            temporary = self.root / (".execution-renew-" + secrets.token_hex(16))
            try:
                output = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(output, "w") as stream:
                    json.dump(value, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                self._sync()
            finally:
                temporary.unlink(missing_ok=True)
            return value["expires_at"]

    def renew(self, session_id, scope, *, token, lifetime_sec):
        """Extend this owner's existing grant without changing its authority."""
        import fcntl
        import hmac

        if type(lifetime_sec) is not int or not 60 <= lifetime_sec <= 604800:
            raise ValueError("runtime grant renewal requires bounded retention")
        path = self.path(run_key(session_id), scope)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        temporary = self.root / (".renew-write-" + secrets.token_hex(16))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            value = self._load(run_key(session_id), scope)
            if not hmac.compare_digest(
                value["token_digest"], hashlib.sha256(token.encode()).hexdigest()
            ):
                raise ValueError("runtime grant belongs to another owner")
            requested_expiry = time.time() + lifetime_sec
            if value["expires_at"] >= requested_expiry:
                return value["expires_at"]
            value["expires_at"] = requested_expiry
            output = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(output, "w") as stream:
                json.dump(value, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            self._sync()
            return value["expires_at"]
        finally:
            temporary.unlink(missing_ok=True)
            os.close(fd)

    def _sync(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def revoke_session(session_id):
    root = os.environ.get("LIFEWORLD_RUNTIME_INGRESS_STATE")
    if root:
        Registry(root).revoke(session_id)
