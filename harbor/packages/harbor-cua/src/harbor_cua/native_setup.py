"""Setup-only installation of native protocol clients."""

import base64
import hashlib
from pathlib import Path
import shlex


async def install_native_source(environment, source: Path, target: str, *, owner: str):
    native = callable(getattr(environment, "open_native_process", None))
    data = source.read_bytes()
    check = native_source_check(source, target, owner=owner)
    existing = await environment.exec(
        "python3 -c " + shlex.quote(check),
        user=environment.default_user if native else "root",
        timeout_sec=30,
    )
    if existing.return_code == 0:
        return
    if native:
        raise RuntimeError(
            "native guest image is missing its exact preinstalled protocol client"
        )
    if existing.return_code != 3:
        raise RuntimeError(
            "installed native protocol client differs from the current immutable source"
        )
    for offset in range(0, max(len(data), 1), 16384):
        encoded = base64.b64encode(data[offset : offset + 16384]).decode()
        flags = "os.O_CREAT|os.O_EXCL" if offset == 0 else "os.O_APPEND"
        code = (
            "import os,pwd,base64; from pathlib import Path; "
            f"p=Path({target!r}); p.parent.mkdir(parents=True,exist_ok=True); "
            f"fd=os.open(p,os.O_WRONLY|os.O_NOFOLLOW|{flags},0o444); "
            f"f=os.fdopen(fd,'wb'); f.write(base64.b64decode({encoded!r})); "
            f"f.flush(); os.fsync(f.fileno()); os.fchown(f.fileno(),pwd.getpwnam({owner!r}).pw_uid,-1); f.close()"
        )
        result = await environment.exec(
            "python3 -c " + shlex.quote(code), user="root", timeout_sec=30
        )
        if result.return_code:
            raise RuntimeError("native protocol client installation failed")


def native_source_check(source: Path, target: str, *, owner: str):
    """Pure launch-time verification; never opens a setup process in the guest."""
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    return (
        "import hashlib,pwd,sys; from pathlib import Path; "
        f"p=Path({target!r}); "
        "sys.exit(3) if not p.exists() else None; "
        f"assert not p.is_symlink() and p.stat().st_uid==pwd.getpwnam({owner!r}).pw_uid and not p.stat().st_mode&0o022; "
        f"assert hashlib.sha256(p.read_bytes()).hexdigest()=={digest!r}"
    )


def native_write_command(target: str, data: bytes):
    """Write run-owned configuration from the single primary startup process."""
    encoded = base64.b64encode(data).decode()
    code = (
        "import os,base64; from pathlib import Path; "
        f"p=Path({target!r}); p.parent.mkdir(parents=True,exist_ok=True); "
        "fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o600); "
        f"f=os.fdopen(fd,'wb'); f.write(base64.b64decode({encoded!r})); f.close()"
    )
    return "python3 -c " + shlex.quote(code)


def native_launch_argv(argv, commands, *, checks=()):
    """Keep credentials in the primary initializer, never in its setup shells.

    The sealed desktop intentionally strips model credentials in ordinary
    shells. Preserve that boundary and exec the real harness directly from
    this primary process after all checks have succeeded. Immutable-client
    checks run inside this initializer: a shell intentionally enters the work
    command cgroup, which cannot read the protected runtime implementation.
    ``checks`` contains controller-generated Python, never task or agent input.
    """
    # This program is visible in the guest process table until it execs the
    # harness. Match credentials by conventional suffix so the argv names no
    # platform-specific variables; the set is a superset of the former list.
    suffixes = ("_API_KEY", "_AUTH_TOKEN", "_OAUTH_TOKEN")
    program = (
        "import os,subprocess; os.umask(0o077); "
        f"checks={list(checks)!r}; "
        "[exec(compile(c,'<startup-check>','exec'),{}) for c in checks]; "
        "env={k:v for k,v in os.environ.items() "
        f"if not k.endswith({suffixes!r})}}; "
        f"commands={list(commands)!r}; "
        "[subprocess.run(['/bin/bash','-lc',c],env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,check=True) for c in commands]; "
        f"argv={list(argv)!r}; os.execvpe(argv[0],argv,dict(os.environ))"
    )
    return ["/usr/bin/python3", "-I", "-c", program]
