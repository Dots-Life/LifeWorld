"""Single-machine World Engine backend on a local Docker daemon.

This backend runs one isolated World Engine instance per Trial using two local
Docker containers:

* the Engine container runs with a read-only root filesystem, private state
  volumes, and a reduced Linux capability set;
* the gateway container shares the Engine's network namespace and publishes
  only the selected product routes and native-time port over loopback;
* privileged requests use ``docker exec`` with the shared start sentinel,
  stdin gate, and return-code marker defined in ``engine_runtime.py``.

The model gateway runs as a bare process on the Docker host
(``run_local_trial.sh``), so ``--add-host host.docker.internal:host-gateway``
paired with the base_url rewrite in ``environment.py:_actor_model_env`` lets
the Actor inside the Engine container reach it.

Nothing here needs a path shared between the controller and the Docker host:
the Task artifact is streamed through ``docker exec`` stdin, and the gateway
configuration is passed to its container by environment.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import time
from typing import Any

from harbor.environments.lifeworld.engine_runtime import (
    _EXEC_CALLER_GRACE_SEC,
    _NATIVE_GATEWAY_PORT,
    _PRIVILEGED_EXEC_GATE,
    _PRIVILEGED_EXEC_RC_MARKER,
    _PRIVILEGED_EXEC_START_SEC,
    _PRIVILEGED_EXEC_STARTED,
    _TASK_ARTIFACT_INIT,
    EngineHttpError,
    EnginePodFailedError,
    EnginePodIdentityLostError,
    EngineResourceOwnershipError,
    EngineExecTransportError,
    LifeWorldEngineRuntime,
    PrivilegedExecNotStartedError,
)
from harbor.models.trial.outcome import ClassifiedTrialError, WorldEngineFaultError

_SESSION_LABEL = "sh.harbor.lifeworld.session"
_INSTANCE_LABEL = "sh.harbor.lifeworld.instance"
_ROLE_LABEL = "sh.harbor.lifeworld.role"
_QUANTITY = re.compile(r"(\d+)(Ki|Mi|Gi|Ti|k|M|G|T)?")
_UNITS = {
    None: 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
}


def _memory_bytes(value: str | None) -> int | None:
    """Convert a memory quantity string (e.g. ``2Gi``) to bytes for ``docker --memory``."""
    if not value:
        return None
    match = _QUANTITY.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"unsupported Engine memory limit for Docker: {value!r}")
    return int(match.group(1)) * _UNITS[match.group(2)]


def _cpus(value: str | None) -> str | None:
    """Convert a CPU quantity string (``2`` or ``500m``) for ``--cpus``."""
    if not value:
        return None
    value = value.strip()
    if value.endswith("m"):
        return f"{int(value[:-1]) / 1000:g}"
    return f"{float(value):g}"


class DockerEngineRuntime(LifeWorldEngineRuntime):
    """Own one World Engine and its gateway as two local Docker containers."""

    def __init__(
        self,
        *,
        docker: str = "docker",
        publish_host: str = "127.0.0.1",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if not docker or not isinstance(docker, str):
            raise ValueError("engine_docker_bin must name the docker CLI")
        if publish_host not in {"127.0.0.1", "0.0.0.0"} and not re.fullmatch(
            r"\d{1,3}(?:\.\d{1,3}){3}", publish_host
        ):
            raise ValueError("engine_docker_publish_host must be an IPv4 address")
        self.docker = docker
        self.publish_host = publish_host
        self.gateway_name = f"{self.name}-gw"
        self._relay_proc: asyncio.subprocess.Process | None = None
        self._relay_lock = asyncio.Lock()

    # -- identity -------------------------------------------------------------

    @property
    def docker_labels(self) -> dict[str, str]:
        return {
            _SESSION_LABEL: self.labels["harbor.sh/session"],
            _INSTANCE_LABEL: self.name,
        }

    async def _docker(
        self,
        *args: str,
        stdin: bytes | None = None,
        timeout: float = 120,
        check: bool = True,
    ) -> tuple[str, str, int]:
        process = await asyncio.create_subprocess_exec(
            self.docker,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin), timeout=timeout
            )
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        out = stdout.decode(errors="replace")
        err = stderr.decode(errors="replace")
        if check and process.returncode:
            raise RuntimeError(
                f"docker {args[0]} failed ({process.returncode}): {err.strip()[-2000:]}"
            )
        return out, err, process.returncode

    async def _inspect(self, name: str) -> dict[str, Any] | None:
        out, err, code = await self._docker(
            "container", "inspect", name, timeout=30, check=False
        )
        if code:
            if "No such" in err or "no such" in err:
                return None
            raise RuntimeError(f"docker inspect {name} failed: {err.strip()[-500:]}")
        rows = json.loads(out)
        return rows[0] if rows else None

    def _owned(self, info: dict[str, Any]) -> bool:
        labels = (info.get("Config") or {}).get("Labels") or {}
        return all(labels.get(key) == value for key, value in self.docker_labels.items())

    # -- creation -------------------------------------------------------------

    def _engine_run_args(self, engine_env, dataset_mount) -> list[str]:
        config = self.config
        args = [
            "run",
            "--detach",
            "--name",
            self.name,
            "--hostname",
            "engine",
            "--read-only",
            "--cap-drop",
            "ALL",
            *(
                arg
                for cap in ("DAC_OVERRIDE", "KILL", "SETGID", "SETUID", "SYS_CHROOT")
                for arg in ("--cap-add", cap)
            ),
            "--security-opt",
            "no-new-privileges",
            "--user",
            f"{config.engine_run_as_user}:{config.engine_run_as_group}",
            "--tmpfs",
            "/tmp:rw,exec,mode=1777",
            "--mount",
            "type=volume,dst=/task",
            "--mount",
            "type=volume,dst=/engine-state",
            "--mount",
            "type=volume,dst=/engine-notifications",
            # Only the gateway listeners leave the namespace; the Engine's own
            # public and privileged ports are never published.
            "--publish",
            f"{self.publish_host}::{config.gateway_port}",
            "--publish",
            f"{self.publish_host}::{_NATIVE_GATEWAY_PORT}",
            # The Actor's model-service base_url is rewritten to this host
            # (environment.py:_actor_model_env) because the model gateway is a
            # bare process on the Docker host (run_local_trial.sh), not a
            # container sharing this one's network namespace the way it would
            # share a Kubernetes Pod's.
            "--add-host",
            "host.docker.internal:host-gateway",
        ]
        for key, value in self.docker_labels.items():
            args += ["--label", f"{key}={value}"]
        args += ["--label", f"{_ROLE_LABEL}=engine"]
        memory = _memory_bytes(config.engine_limits.get("memory"))
        if memory:
            args += ["--memory", str(memory)]
        cpus = _cpus(config.engine_limits.get("cpu"))
        if cpus:
            args += ["--cpus", cpus]
        if dataset_mount is not None:
            for volume in dataset_mount.volumes:
                args += [
                    "--mount",
                    f"type=bind,src={volume.host_path},dst={volume.mount_path},readonly",
                ]
        for key, value in sorted(engine_env.items()):
            args += ["--env", f"{key}={value}"]
        # The Engine waits for its Task files before building the World.
        start = (
            "while [ ! -f /task/.lifeworld-ready ]; do sleep 0.2; done; "
            "exec /engine/start.sh"
        )
        args += [config.image, "/bin/sh", "-c", start]
        return args

    async def _unpack_task(self, artifact) -> None:
        """Stream the verified Task artifact into the Engine's /task volume.

        Runs the same verifier and extractor as the Kubernetes init container,
        then marks the volume ready, which releases the Engine's start command.
        """
        script = (
            "set -e; umask 077; cat > /tmp/task.tar.gz; "
            + shlex.join(
                [
                    "python3",
                    "-c",
                    _TASK_ARTIFACT_INIT,
                    "/tmp/task.tar.gz",
                    "/task",
                    artifact.sha256,
                    str(artifact.compressed_bytes),
                    str(artifact.uncompressed_bytes),
                ]
            )
            + "; rm -f /tmp/task.tar.gz; chmod -R a+rX /task; touch /task/.lifeworld-ready"
        )
        payload = artifact.path.read_bytes()
        _out, err, code = await self._docker(
            "exec", "-i", self.name, "/bin/sh", "-c", script,
            stdin=payload, timeout=300, check=False,
        )
        if code:
            raise EnginePodFailedError(
                f"Engine artifact initialization failed (exit_code={code}): {err[-2000:]}"
            )

    def _gateway_run_args(self) -> list[str]:
        args = [
            "run",
            "--detach",
            "--name",
            self.gateway_name,
            "--network",
            f"container:{self.name}",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            f"101:{self.config.engine_run_as_group}",
            "--tmpfs",
            "/var/cache/nginx:rw,mode=1777",
            "--tmpfs",
            "/var/run:rw,mode=1777",
            "--tmpfs",
            "/tmp:rw,mode=1777",
        ]
        for key, value in self.docker_labels.items():
            args += ["--label", f"{key}={value}"]
        args += ["--label", f"{_ROLE_LABEL}=gateway"]
        args += [
            self.config.gateway_image,
            "/bin/sh",
            "-c",
            'while [ ! -f /tmp/nginx.conf.ready ]; do sleep 0.05; done; '
            'exec nginx -c /tmp/nginx.conf -g "daemon off;"',
        ]
        return args

    async def _create_containers(self) -> None:
        # Validate shared data before creating anything.
        self.artifact_store.staging_directory(self.environment_dir)
        self._created = True  # Cleanup now owns this run, even if creation fails.
        engine_env, dataset_mount = self.engine_environment()
        with self.task_artifact() as artifact:
            out, _err, _code = await self._docker(
                *self._engine_run_args(engine_env, dataset_mount), timeout=600
            )
            container_id = out.strip().splitlines()[-1] if out.strip() else ""
            if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                raise RuntimeError("docker run did not report the Engine container ID")
            self._pod_uid = container_id
            await self._unpack_task(artifact)
        # Stream the gateway config (which carries the native-time token and can
        # exceed Linux's 128 KiB MAX_ARG_STRLEN for multi-app tasks) into the
        # container's tmpfs over docker exec stdin — never via envp or host disk.
        await self._docker(*self._gateway_run_args(), timeout=300)
        gateway_config = self.render_gateway_config().encode("utf-8")
        _out, err, code = await self._docker(
            "exec", "-i", self.gateway_name, "/bin/sh", "-c",
            "umask 077 && cat > /tmp/nginx.conf && touch /tmp/nginx.conf.ready",
            stdin=gateway_config, timeout=60, check=False,
        )
        if code:
            raise RuntimeError(
                f"docker exec (gateway config) failed (exit_code={code}): {err[-2000:]}"
            )

    async def _published(self, port: int) -> str:
        out, _err, _code = await self._docker(
            "port", self.name, f"{port}/tcp", timeout=30
        )
        for line in out.splitlines():
            host, _sep, published = line.strip().rpartition(":")
            if published.isdigit() and "." in host:
                address = self.publish_host if self.publish_host != "0.0.0.0" else "127.0.0.1"
                return f"http://{address}:{published}"
        raise RuntimeError(f"Engine container publishes no address for port {port}")

    async def start(self) -> None:
        try:
            await self._create_containers()
            await self._wait_ready()
            self.public_base_url = await self._published(self.config.gateway_port)
            self.native_base_url = await self._published(_NATIVE_GATEWAY_PORT)
        except BaseException as error:
            try:
                await self.stop(delete=True)
            except BaseException as cleanup_error:
                error.add_note(
                    "Engine startup cleanup also failed: "
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                )
            if isinstance(error, (asyncio.CancelledError, ClassifiedTrialError)):
                raise
            raise WorldEngineFaultError(
                f"World Engine startup failed: {type(error).__name__}: {error}",
                code="world_engine_start_failed",
                phase="world_engine_start",
                retryable=True,
            ) from error

    async def _wait_ready(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.ready_timeout_sec
        last_detail = "container not observed"
        probe = (
            "python3 -c \"import sys,urllib.request;"
            f"sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:{self.config.privileged_port}/health',timeout=5).status==200 else 1)\""
        )
        while loop.time() < deadline:
            for name in (self.name, self.gateway_name):
                info = await self._inspect(name)
                state = (info or {}).get("State") or {}
                if info is None or state.get("Status") in {"exited", "dead"}:
                    role = "engine" if name == self.name else "gateway"
                    raise EnginePodFailedError(
                        f"World Engine {role} container "
                        f"{'is missing' if info is None else 'exited with ' + str(state.get('ExitCode'))}: "
                        f"{(await self.read_logs(container=role))[-4000:]}"
                    )
            _out, _err, code = await self._docker(
                "exec", self.name, "/bin/sh", "-c", probe, timeout=30, check=False
            )
            if code == 0:
                gateway_ok = await self._docker(
                    "exec",
                    self.gateway_name,
                    "wget",
                    "-q",
                    "-O",
                    "/dev/null",
                    f"http://127.0.0.1:{self.config.gateway_port}/healthz",
                    timeout=30,
                    check=False,
                )
                health = await self.request_privileged("GET", "/health")
                if gateway_ok[2] == 0 and health.get("ok") is True:
                    info = await self._inspect(self.name) or {}
                    networks = (info.get("NetworkSettings") or {}).get("Networks") or {}
                    self.pod_ip = next(
                        (row.get("IPAddress") for row in networks.values() if row.get("IPAddress")),
                        None,
                    )
                    self.logger.info("World Engine container %s is ready", self.name)
                    return
                last_detail = f"gateway_ready={gateway_ok[2] == 0}, health={health.get('ok')}"
            else:
                last_detail = "Engine HTTP server not listening yet"
            await asyncio.sleep(3)
        raise TimeoutError(
            f"World Engine container {self.name} not ready within "
            f"{self.config.ready_timeout_sec}s ({last_detail})"
        )

    # -- liveness -------------------------------------------------------------

    async def assert_running_identity(self, *, timeout_sec: float = 10) -> None:
        uid = self._pod_uid
        if uid is None:
            raise RuntimeError("World Engine container ID has not been established")
        info = await asyncio.wait_for(self._inspect(self.name), timeout=timeout_sec + 2)
        if info is None:
            raise EnginePodIdentityLostError(
                f"World Engine container {self.name} ({uid[:12]}) no longer exists"
            )
        if info.get("Id") != uid:
            raise EnginePodIdentityLostError(
                f"World Engine container {self.name} was replaced: {uid[:12]} -> {str(info.get('Id'))[:12]}"
            )
        if not (info.get("State") or {}).get("Running"):
            raise EnginePodIdentityLostError(
                f"World Engine container {self.name} ({uid[:12]}) has terminated"
            )

    # -- persistent privileged relay (I-4) ------------------------------------

    _PRIVILEGED_RELAY_SCRIPT = (
        "import http.client, json, sys\n"
        "port = int(sys.argv[1])\n"
        "conn = None\n"
        "for raw in sys.stdin:\n"
        "    if not raw.strip():\n"
        "        continue\n"
        "    req = json.loads(raw)\n"
        "    method = req['method']\n"
        "    path = req['path']\n"
        "    body = req.get('body')\n"
        "    timeout = req.get('timeout')\n"
        "    headers = {'Content-Type': 'application/json'} if body is not None else {}\n"
        "    payload = body.encode('utf-8') if body is not None else None\n"
        "    for retry in range(2):\n"
        "        try:\n"
        "            if conn is None:\n"
        "                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout or 30)\n"
        "            else:\n"
        "                conn.timeout = timeout or 30\n"
        "            conn.request(method, path, body=payload, headers=headers)\n"
        "            resp = conn.getresponse()\n"
        "            data = resp.read().decode('utf-8', errors='replace')\n"
        "            rc = 0 if 200 <= resp.status < 400 else 22\n"
        "            sys.stdout.write(json.dumps({'rc': rc, 'body': data, 'err': ''}) + '\\n')\n"
        "            sys.stdout.flush()\n"
        "            break\n"
        "        except Exception as exc:\n"
        "            try:\n"
        "                if conn is not None:\n"
        "                    conn.close()\n"
        "            except Exception:\n"
        "                pass\n"
        "            conn = None\n"
        "            if retry == 1:\n"
        "                sys.stdout.write(json.dumps({'rc': 7, 'body': '', 'err': f'{type(exc).__name__}: {exc}'}) + '\\n')\n"
        "                sys.stdout.flush()\n"
    )

    async def _close_privileged_relay(self) -> None:
        proc = self._relay_proc
        self._relay_proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass

    async def _ensure_privileged_relay(self) -> asyncio.subprocess.Process:
        if self._relay_proc is not None and self._relay_proc.returncode is None:
            return self._relay_proc
        await self._close_privileged_relay()
        proc = await asyncio.create_subprocess_exec(
            self.docker,
            "exec",
            "-i",
            self.name,
            "python3",
            "-u",
            "-c",
            self._PRIVILEGED_RELAY_SCRIPT,
            str(self.config.privileged_port),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._relay_proc = proc
        return proc

    async def _dispatch_privileged_http(
        self,
        *,
        method: str,
        path: str,
        command: list[str],
        body_bytes: bytes | None,
        timeout_sec: float | None,
        streaming: bool,
    ) -> tuple[str, str, int]:
        if streaming:
            return await self._exec_engine_command(
                command,
                body_bytes=body_bytes,
                timeout_sec=timeout_sec,
                streaming=True,
            )
        async with self._relay_lock:
            try:
                proc = await self._ensure_privileged_relay()
                assert proc.stdin is not None and proc.stdout is not None
                frame = json.dumps(
                    {
                        "method": method,
                        "path": path,
                        "body": body_bytes.decode("utf-8") if body_bytes is not None else None,
                        "timeout": timeout_sec,
                    },
                    separators=(",", ":"),
                ) + "\n"
                proc.stdin.write(frame.encode("utf-8"))
                await proc.stdin.drain()
                wait_budget = None if timeout_sec is None else timeout_sec + 5.0
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=wait_budget)
                if not line:
                    raise PrivilegedExecNotStartedError(
                        "persistent privileged relay closed before answering"
                    )
                reply = json.loads(line.decode("utf-8"))
                return str(reply.get("body") or ""), str(reply.get("err") or ""), int(reply["rc"])
            except Exception:
                await self._close_privileged_relay()
                raise

    # -- privileged requests --------------------------------------------------

    async def _exec_engine_command(
        self,
        command: list[str],
        *,
        body_bytes: bytes | None = None,
        timeout_sec: float | None = 30,
        streaming: bool = False,
    ) -> tuple[str, str, int]:
        """Run a gated command in the Engine container only (``docker exec``)."""
        process = await asyncio.create_subprocess_exec(
            self.docker,
            "exec",
            "-i",
            self.name,
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr_parts: list[bytes] = []
        stdout_parts: list[bytes] = []
        sentinel = (_PRIVILEGED_EXEC_STARTED + "\n").encode()

        async def drain_stderr() -> None:
            assert process.stderr is not None
            while chunk := await process.stderr.read(65536):
                stderr_parts.append(chunk)

        stderr_task = asyncio.create_task(drain_stderr())
        try:
            # Phase 1: the Engine-side shell reports it exists before anything
            # is released to it, so a stall here never delivered the request.
            start_deadline = time.monotonic() + _PRIVILEGED_EXEC_START_SEC
            while sentinel not in b"".join(stderr_parts):
                if process.returncode is not None or stderr_task.done():
                    raise PrivilegedExecNotStartedError(
                        "privileged exec closed before the Engine command started: "
                        + b"".join(stderr_parts).decode(errors="replace")[-500:]
                    )
                if time.monotonic() > start_deadline:
                    raise PrivilegedExecNotStartedError(
                        f"privileged exec did not start within {_PRIVILEGED_EXEC_START_SEC:.0f}s "
                        "(request not sent)"
                    )
                await asyncio.sleep(0.01)
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(_PRIVILEGED_EXEC_GATE + (body_bytes or b""))
            await process.stdin.drain()
            process.stdin.close()

            released_at = time.monotonic()
            deadline = (
                None
                if timeout_sec is None
                else released_at + timeout_sec + (0 if streaming else 5)
            )
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError(
                        "privileged exec completion marker was not received "
                        f"({sum(map(len, stdout_parts))} stdout bytes in "
                        f"{time.monotonic() - released_at:.1f}s)"
                    )
                try:
                    chunk = await asyncio.wait_for(
                        process.stdout.read(65536),
                        timeout=None if remaining is None else max(0.01, remaining),
                    )
                except TimeoutError:
                    continue
                if not chunk:
                    break
                stdout_parts.append(chunk)
                if streaming and timeout_sec is not None:
                    deadline = time.monotonic() + timeout_sec
            await asyncio.wait_for(process.wait(), timeout=_EXEC_CALLER_GRACE_SEC)
            await asyncio.wait_for(stderr_task, timeout=_EXEC_CALLER_GRACE_SEC)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            stderr_task.cancel()
            raise
        output = b"".join(stdout_parts).decode("utf-8", errors="strict")
        stderr_text = b"".join(stderr_parts).decode(errors="replace").replace(
            _PRIVILEGED_EXEC_STARTED + "\n", "", 1
        )
        payload, marker, status = output.rpartition(f"\n{_PRIVILEGED_EXEC_RC_MARKER}")
        return_code_text, newline, _rest = status.partition("\n")
        if not marker or not newline:
            if process.returncode == 125:
                raise EngineExecTransportError(
                    f"docker exec failed for {self.name}: {stderr_text.strip()[-500:]}"
                )
            raise RuntimeError("privileged exec stream closed without completion marker")
        return payload, stderr_text, int(return_code_text)

    # -- logs and cleanup ----------------------------------------------------

    async def read_logs(self, *, container: str = "engine") -> str:
        if not self._created:
            return ""
        name = self.gateway_name if container == "gateway" else self.name
        out, err, code = await self._docker(
            "logs", "--timestamps", name, timeout=60, check=False
        )
        if code:
            return ""
        return out + err

    async def _remove_containers(self) -> None:
        for name, verify_id in ((self.gateway_name, None), (self.name, self._pod_uid)):
            info = await self._inspect(name)
            if info is None:
                continue
            if not self._owned(info):
                raise EngineResourceOwnershipError(
                    f"Cannot establish session ownership of container {name}; leaving it intact"
                )
            if verify_id is not None and info.get("Id") != verify_id:
                raise EngineResourceOwnershipError(
                    f"Container {name} was replaced ({verify_id[:12]} -> {str(info.get('Id'))[:12]}); leaving it intact"
                )
            await self._docker("rm", "--force", "--volumes", info["Id"], timeout=120)

    async def cleanup_abandoned(self) -> None:
        await self._remove_containers()
        self.artifact_store.release()

    async def stop(self, *, delete: bool) -> None:
        from lifeworld.service_ingress.registry import revoke_session

        await self._close_privileged_relay()
        revoke_session(self.session_id)
        if not self._created or not delete:
            return
        try:
            await self._remove_containers()
            self.artifact_store.release()
        except BaseException as error:
            if isinstance(error, (asyncio.CancelledError, ClassifiedTrialError)):
                raise
            raise WorldEngineFaultError(
                f"World Engine shutdown failed: {type(error).__name__}: {error}",
                code="world_engine_stop_failed",
                phase="world_engine_cleanup",
            ) from error
        finally:
            self._created = False
            self.public_base_url = None
            self.native_base_url = None
            self.pod_ip = None


def _docker_client_env() -> dict[str, str]:
    """The docker CLI's own environment (socket, config), nothing else."""
    import os

    keep = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")
    return {key: os.environ[key] for key in keep if key in os.environ}


__all__ = ["DockerEngineRuntime", "EngineHttpError"]
