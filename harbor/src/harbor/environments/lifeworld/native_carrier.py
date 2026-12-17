"""Deploy one native runtime to an already-owned ECS carrier.

The owned carrier CUA connection is used only by this lifecycle adapter. Ordinary exec,
file operations and CUA are provided by NativeGuestClient after attachment.
"""

import asyncio
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from .native_client import NativeCuaClient, NativeGuestClient, _complete
from .native_diagnostics import NativeDiagnosticArchive


def _write_close_diagnostics(path, logs):
    temporary = path.with_suffix(".pending")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(logs, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def gateway_upstreams(environment):
    """Keep service URL paths, TLS and transport authority outside the guest."""
    ingress = getattr(environment, "_runtime_ingress", None)
    if ingress is not None:
        return ingress.upstream("products"), ingress.upstream("models")
    mode = environment._kwargs.get("engine_gateway_host_mode", "preserve")
    if mode not in {"preserve", "upstream"}:
        raise ValueError("engine_gateway_host_mode must be preserve or upstream")
    product = {
        "url": environment._engine.public_base_url,
        "host_mode": mode,
        "headers": {},
        "forward_product_host": mode == "upstream",
    }
    model = {
        "url": os.environ["LIFEWORLD_MODEL_BASE_URL"],
        "host_mode": "upstream",
        "headers": {},
        "forward_product_host": False,
    }
    return product, model


def bundle_source(output) -> str | None:
    """Where provisioning took the runtime bundle from: baked, cached or http."""
    for line in str(output or "").splitlines():
        line = line.strip()
        if line.startswith("{") and "bundle_source" in line:
            try:
                value = json.loads(line).get("bundle_source")
            except ValueError:
                continue
            if isinstance(value, str):
                return value
    return None


class NativeCarrier:
    def __init__(self, environment):
        self.environment = environment
        self.run_id = (
            "computer-"
            + hashlib.sha256(environment.session_id.encode()).hexdigest()[:24]
        )
        # These host paths reach the guest kernel command line (/proc/cmdline),
        # so they use the same neutral "computer" naming as the guest itself.
        self.directory = "/var/lib/computer/runs/" + self.run_id
        self.bundle_root = None
        self.bundle_source = None
        self.subnet = "192.168.254.0/30"
        self.gateway = "192.168.254.1"
        self.client = None
        self.cua = None
        self.launched = False
        self._close_task = None
        self._diagnostic_archive = None

    async def command(self, script, timeout):
        try:
            return await self.environment._host_carrier.command(script, timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Lifecycle scripts carry management tokens; never expose arbitrary
            # provider diagnostics in Trial failures.
            raise RuntimeError("native carrier lifecycle transport failed") from None

    async def provision(self):
        bundle = self.environment._kwargs.get("native_bundle")
        if type(bundle) is not dict or set(bundle) != {"url", "sha256"}:
            raise ValueError("native carrier requires a pinned runtime bundle")
        digest = bundle["sha256"]
        if type(digest) is not str or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("invalid native bundle digest")
        url = urlsplit(bundle["url"])
        local_file = None
        if url.scheme == "file":
            # Only the local backend can read a controller-side file: remote
            # carriers would resolve it on another machine.
            if getattr(self.environment, "carrier_kind", None) != "local":
                raise ValueError("file:// runtime bundles require the local backend")
            if url.netloc not in ("", "localhost") or not url.path.startswith("/"):
                raise ValueError("invalid local runtime bundle path")
            local_file = url.path
        elif (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
        ):
            raise ValueError("invalid native bundle download URL")
        self.bundle_root = "/var/lib/computer/bundles/" + digest
        ingress = getattr(self.environment, "_runtime_ingress", None)
        download = (
            ingress.bundle()
            if ingress is not None and local_file is None
            else {"url": bundle["url"], "headers": {}}
        )
        # A local bundle file is used like the image-baked copy: copied, then
        # accepted only if its digest matches.
        baked = local_file or "/opt/lifeworld/native-bundles/" + digest + ".tar.zst"
        code = f"""
import hashlib,json,os,pathlib,subprocess,urllib.request,uuid
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise RuntimeError('runtime artifact redirects are forbidden')
root=pathlib.Path({self.bundle_root!r})
root.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
if root.exists():
    print(json.dumps({{'bundle_source':'cached'}}),flush=True)
else:
    stage=root.with_name(root.name+'.'+uuid.uuid4().hex)
    stage.mkdir(mode=0o700)
    archive=stage/'bundle.tar.zst'
    request=urllib.request.build_opener(urllib.request.ProxyHandler({{}}),NoRedirect())
    chunk_size=256*1024*1024
    offset=0
    total=None
    baked=pathlib.Path({baked!r})
    bundle_from='http'
    if baked.is_file() and not baked.is_symlink():
        # Copy of the pinned bundle shipped read-only in the transport image.
        # The digest check after this block still decides; a copy that does not
        # match is discarded and the bundle is fetched from the platform.
        import shutil
        shutil.copyfile(baked,archive)
        with archive.open('rb') as stream:
            local=hashlib.sha256()
            for block in iter(lambda:stream.read(1024*1024),b''):local.update(block)
        if local.hexdigest()=={digest!r}:
            total=offset=archive.stat().st_size
            bundle_from='baked' if {local_file!r} is None else 'local'
        else:
            archive.unlink()
            if {local_file!r} is not None:raise RuntimeError('local runtime bundle digest mismatch')
            bundle_from='http-after-baked-mismatch'
    elif {local_file!r} is not None:
        raise RuntimeError('local runtime bundle file is missing')
    with archive.open('ab' if offset else 'wb') as output:
        while total is None or offset < total:
            source=urllib.request.Request(
                {download["url"]!r},
                headers={download["headers"]!r},
            )
            source.add_header('Range','bytes='+str(offset)+'-')
            with request.open(source,timeout=120) as response:
                content_range=response.headers.get('Content-Range')
                if response.status == 206:
                    total=int(content_range.rsplit('/',1)[1])
                elif offset == 0:
                    length=response.headers.get('Content-Length')
                    total=offset+int(length) if length is not None else None
                else:
                    raise RuntimeError('bundle server ignored a required range request')
                received=0
                while True:
                    block=response.read(min(chunk_size,1024*1024))
                    if not block: break
                    output.write(block)
                    received+=len(block)
            offset+=received
            if received == 0 and (total is None or offset < total):
                raise RuntimeError('bundle range download made no progress')
            if total is None:
                break
    with archive.open('rb') as stream:
        digest=hashlib.sha256()
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
    actual_digest=digest.hexdigest()
    if actual_digest!={digest!r}:
        raise RuntimeError(
            'native runtime bundle digest mismatch: '
            + 'expected=' + {digest!r}
            + ' actual=' + actual_digest
            + ' bytes=' + str(archive.stat().st_size)
        )
    print(json.dumps({{'bundle_source':bundle_from}}),flush=True)
    subprocess.run(['tar','--zstd','-xf',str(archive),'-C',str(stage),'--no-same-owner'],check=True)
    archive.unlink()
    (stage/'bundle.sha256').write_text(digest.hexdigest())
    try:
        stage.rename(root)
    except OSError:
        if not root.exists():
            raise
        import shutil
        shutil.rmtree(stage, ignore_errors=True)
if (root/'bundle.sha256').read_text()!={digest!r}:raise RuntimeError('native bundle identity mismatch')
manifest=json.loads((root/'artifacts.json').read_text())
for item in manifest.values():
    relative=pathlib.PurePosixPath(item['path'])
    if relative.is_absolute() or '..' in relative.parts:raise ValueError('invalid bundle artifact')
    item['path']=str(root/relative)
(root/'current.json').write_text(json.dumps(manifest))
print(json.dumps({{'root':str(root)}}))
"""
        self.environment._host_carrier.taint()
        for attempt in range(2):
            try:
                output = await self.command(
                    "python3 - <<'NATIVE_PROVISION'\n" + code + "\nNATIVE_PROVISION\n",
                    900,
                )
                self.bundle_source = bundle_source(output)
                break
            except RuntimeError:
                if attempt == 1:
                    raise
                self.environment.logger.warning(
                    "Native runtime bundle provisioning failed; retrying once"
                )
                await asyncio.sleep(2)
        # A native run changes the carrier. Releasing it must request a reset.
        self.environment._host_carrier.taint()

    async def start(self):
        if self.bundle_root is None:
            raise RuntimeError("native runtime artifacts were not prepared")
        env = self.environment
        world = env._engine.native_time_connection()
        if getattr(env, "_runtime_ingress", None) is not None:
            world = env._runtime_ingress.native_time()
        from .environment import guest_product_domains

        application, model = gateway_upstreams(env)
        address = env._host_carrier.control_host
        config = {
            "run_id": self.run_id,
            "directory": self.directory,
            "artifact_manifest": self.bundle_root + "/current.json",
            "world_url": world["url"],
            "world_headers": world["headers"],
            "network": {
                "subnet": "192.168.254.0/30",
                "ports": [
                    {"protocol": "tcp", "port": 80},
                    {"protocol": "tcp", "port": 443},
                    {"protocol": "tcp", "port": 8000},
                ],
            },
            "gateway_targets": [
                {
                    "port": 443,
                    "surface": "product",
                    "upstream": application,
                    # Must equal the domains the controller later configures
                    # (desktop products + the model host), which the guest
                    # checks against these TLS identities.
                    "tls_domains": (
                        guest_product_domains(env) if env._desktop_apps else []
                    ),
                },
                {
                    "port": 80,
                    "surface": "product",
                    "upstream": application,
                },
                {
                    "port": 8000,
                    "surface": "model",
                    "upstream": model,
                },
            ],
            "control_host": address,
            "memory_mb": int(env._kwargs.get("native_memory_mb", 6144)),
            "bootstrap_timeout_sec": int(
                env._kwargs.get("native_bootstrap_timeout_sec", 600)
            ),
            "host_lifetime_sec": int(
                env._kwargs.get("native_host_lifetime_sec", 86400)
            ),
            "lifecycle": env._kwargs.get("native_lifecycle", "evaluation"),
            "world_deadline_at": env._world_deadline_at,
            "desktop_locale": env.native_world_locale(),
            "desktop_timezone": env.native_world_timezone(),
        }
        if not env._desktop_apps:
            config["gateway_targets"] = config["gateway_targets"][1:]
            config["network"]["ports"] = [
                item for item in config["network"]["ports"] if item["port"] != 443
            ]
        allocate_subnet = getattr(env, "carrier_kind", None) == "local"
        code = f"""
import fcntl,ipaddress,json,os,pathlib,subprocess,time
directory=pathlib.Path({self.directory!r})
directory.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
cfg={config!r}
def _pick_subnet(default_subnet):
    routes=json.loads(subprocess.check_output(['ip','-j','-4','route','show','table','all']))
    addrs=json.loads(subprocess.check_output(['ip','-j','-4','address','show']))
    blocked_nets=[]
    for route in routes:
        dst=route.get('dst','default')
        if dst!='default':
            try: blocked_nets.append(ipaddress.ip_network(dst,strict=False))
            except ValueError: pass
    blocked_ips=[]
    for iface in addrs:
        for info in iface.get('addr_info',[]):
            try: blocked_ips.append(ipaddress.ip_address(info['local']))
            except (KeyError,ValueError): pass
    for existing in directory.parent.glob('*.json'):
        if existing.name==directory.with_suffix('.json').name:
            continue
        pid_file=existing.with_suffix('.pid')
        alive=False
        if pid_file.is_file():
            try:
                pid=int(pid_file.read_text().strip())
                os.kill(pid,0)
                alive=True
            except Exception:
                alive=False
        if not alive:
            continue
        try:
            other=json.loads(existing.read_text())
            sub=(other.get('network') or {{}}).get('subnet')
            if sub: blocked_nets.append(ipaddress.ip_network(sub,strict=False))
        except Exception:
            pass
    for third in range(254,199,-1):
        for fourth in range(0,256,4):
            cand=ipaddress.ip_network(f'192.168.{{third}}.{{fourth}}/30')
            if any(cand.overlaps(n) for n in blocked_nets):
                continue
            if any(ip in cand for ip in blocked_ips):
                continue
            return str(cand)
    raise RuntimeError('no free /30 native gateway subnet available on host')
lock_path=directory.parent.parent/'.subnet.lock'
lock_path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
lock_fd=os.open(lock_path,os.O_RDWR|os.O_CREAT,0o600)
try:
    if {allocate_subnet!r}:
        fcntl.flock(lock_fd,fcntl.LOCK_EX)
        cfg['network']['subnet']=_pick_subnet(cfg['network']['subnet'])
    chosen_subnet=cfg['network']['subnet']
    chosen_gateway=str(ipaddress.ip_network(chosen_subnet)[1])
    config=directory.with_suffix('.json')
    fd=os.open(config,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as stream:json.dump(cfg,stream)
    log=directory.with_suffix('.log').open('xb')
    os.fchmod(log.fileno(),0o600)
    process=subprocess.Popen([{self.bundle_root + "/python/bin/python3"!r},'-m','lifeworld.time_runtime.host_daemon','--config',str(config)],cwd={self.bundle_root + "/runtime"!r},env={{'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','PYTHONPATH':{self.bundle_root + "/runtime"!r},'PYTHONDONTWRITEBYTECODE':'1','LD_LIBRARY_PATH':{self.bundle_root + "/lib"!r}}},stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
    directory.with_suffix('.pid').write_text(str(process.pid))
finally:
    os.close(lock_fd)
deadline=time.monotonic()+30
while not (directory/'connection.json').exists():
    if process.poll() is not None:raise RuntimeError('native host exited during attachment')
    if time.monotonic()>deadline:raise TimeoutError('native host attachment timed out')
    time.sleep(.1)
conn=json.loads((directory/'connection.json').read_text())
conn['subnet']=chosen_subnet
conn['gateway']=chosen_gateway
print(json.dumps(conn))
"""
        self.launched = True
        value = json.loads(
            await self.command(
                "python3 - <<'NATIVE_START'\n" + code + "\nNATIVE_START\n", 60
            )
        )
        if value["run_id"] != self.run_id:
            raise RuntimeError("native carrier returned another run")
        self.subnet = value.pop("subnet", self.subnet)
        self.gateway = value.pop("gateway", self.gateway)
        self.connection = dict(value)
        value = await env._host_carrier.connect(value)
        self.client = NativeGuestClient(
            value["private_url"],
            token=value["token"],
            run_id=self.run_id,
            request_timeout=config["bootstrap_timeout_sec"] + 30,
            carrier_loss_check=getattr(
                env._host_carrier, "diagnose_native_error", None
            ),
        )
        self.client.gateway = self.gateway
        self.cua = NativeCuaClient(
            value["cua_url"], token=value["cua_token"], logger=env.logger
        )
        if getattr(env, "persistent_workspace", False):
            await env.attach_workspace_controller(self.client, self.cua)
        self._diagnostic_archive = NativeDiagnosticArchive(
            self.client,
            env.trial_paths.trial_dir / "native-runtime-logs",
            run_id=self.run_id,
            logger=env.logger,
        )
        await self._diagnostic_archive.start()
        await self.client.start()
        await self._diagnostic_archive.capture(require_kernel=True)
        return self.client, self.cua

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await _complete(self._close_task)

    async def diagnostic_logs(self):
        # Read only fixed runtime logs; config/connection files contain tokens.
        code = f"""
import json,os,pathlib,stat
directory=pathlib.Path({self.directory!r})
logs={{}}
preview={{'byte_limit_per_log':262144,'encoding':'utf8_lossy_preview_only','truncated':{{}}}}
for name,path in [
    ('host',directory.with_suffix('.log')),
    ('kernel',directory/'guest/kernel.log'),
    ('process',directory/'guest/process.log'),
    ('network',directory/'guest/network.log'),
    ('closed',directory/'closed.json'),
    ('host_resources',directory/'host-resources.json'),
    ('startup_failure',directory/'guest/startup-failure.json'),
]:
    try:descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:continue
    with os.fdopen(descriptor,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):raise ValueError('native diagnostic preview source is not a regular file')
        size=info.st_size
        preview['truncated'][name]=size>262144
        stream.seek(max(0,size-262144))
        logs[name]=stream.read(262144).decode(errors='replace')
logs['_preview']=preview
print(json.dumps(logs))
"""
        value = json.loads(
            await self.command(
                "python3 - <<'NATIVE_LOGS'\n" + code + "\nNATIVE_LOGS\n", 15
            )
        )
        value["_archive"] = (
            {
                "manifest": "native-runtime-logs/manifest.json",
                **self._diagnostic_archive.receipt,
            }
            if self._diagnostic_archive is not None
            else {"complete": False, "status": "not_started"}
        )
        return value

    async def _close(self):
        source_closed = False
        try:
            if self.client is not None:
                try:
                    await self.client.close()
                    source_closed = True
                except Exception:
                    # The host log contains the ExceptionGroup's actual causes.
                    # Retain it before deleting the owned VM; the earlier
                    # terminal snapshot precedes this cleanup operation.
                    try:
                        async with asyncio.timeout(20):
                            logs = await self.diagnostic_logs()
                            path = (
                                self.environment.trial_paths.trial_dir
                                / "native-close-diagnostics.json"
                            )
                            await asyncio.to_thread(
                                _write_close_diagnostics, path, logs
                            )
                    except Exception:
                        self.environment.logger.warning(
                            "Could not retain native close diagnostics", exc_info=True
                        )
                    raise
        finally:
            try:
                if self._diagnostic_archive is not None:
                    await self._diagnostic_archive.finish(source_closed=source_closed)
            except Exception:
                # A controller disk/transport error must not abandon the owned
                # carrier. The archive never claims complete on this path.
                self.environment.logger.warning(
                    "Could not finalize native diagnostic archive", exc_info=True
                )
            finally:
                if self.client is not None:
                    await self.client.aclose()
                if self.cua is not None:
                    await self.cua.aclose()
            if self.launched:
                code = f"""
import os,pathlib,signal,time
directory=pathlib.Path({self.directory!r})
pidfile=directory.with_suffix('.pid')
if pidfile.exists():
    pid=int(pidfile.read_text())
    try:fd=os.pidfd_open(pid)
    except ProcessLookupError:fd=None
    if fd is not None:
        try:
            args=pathlib.Path('/proc/'+str(pid)+'/cmdline').read_bytes().split(b'\\0')
            if os.fsencode(str(directory.with_suffix('.json'))) not in args:raise RuntimeError('native host PID identity changed')
            signal.pidfd_send_signal(fd,signal.SIGTERM)
        finally:os.close(fd)
print('{{"closed":true}}')
"""
                await self.command(
                    "python3 - <<'NATIVE_CLOSE'\n" + code + "\nNATIVE_CLOSE\n", 60
                )
                self.launched = False
