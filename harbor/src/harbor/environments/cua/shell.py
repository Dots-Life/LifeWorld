"""Shell dialects for a VM reached over cua-server: POSIX and Windows.

cua-server takes a command string and runs it. The two guest families need
different command generation:

  * **Quoting.** POSIX gets ``shlex.quote``. Windows requests may pass through
    ``cmd.exe``, which mangles nested double quotes, so every Windows command is
    a PowerShell script shipped base64'd as UTF-16LE.
  * **Paths.** Harbor itself uses rooted POSIX paths such as ``/logs/agent`` on
    every platform. ``native_path`` maps those paths onto the Windows system
    drive while leaving native Windows paths intact.
  * **Users.** POSIX can switch users with sudo. Windows has no unattended
    equivalent here, so the environment warns and ignores a requested user.
  * **Exit codes.** PowerShell must propagate ``$LASTEXITCODE`` explicitly or a
    failed native command can report success.

Everything in this module is pure string generation with no I/O, which keeps
the Windows half unit-testable on a Linux CI host.
"""

from __future__ import annotations

import base64
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass

from harbor.environments.cua.detached_supervisor import SUPERVISOR_SOURCE

# Where a rooted POSIX path lands on windows. Harbor hands out ``/logs/agent``
# and ``/tests`` regardless of platform.
WINDOWS_SYSTEM_DRIVE = "C:"

# Detached jobs live here on windows; /tmp on POSIX.
WINDOWS_TEMP = r"C:\Windows\Temp"


@dataclass(frozen=True)
class DetachedJob:
    """The pieces needed to run one command in the background and collect it.

    ``files`` are written with ``write_text`` before ``launch`` runs; the rest
    are command strings, already wrapped for the dialect.
    """

    files: tuple[tuple[str, str], ...]  # (remote path, content)
    make_dir: str
    launch: str
    done_check: str
    cleanup: str
    out_file: str
    err_file: str
    rc_file: str
    terminate: str | None = None
    exit_check: str | None = None
    heartbeat: str | None = None


class ShellDialect(ABC):
    """Generates command strings for one operating system."""

    os_type: str
    sep: str
    temp_dir: str

    # ------------------------------------------------------------ paths

    @abstractmethod
    def quote(self, value: str) -> str:
        """Quote a value for this dialect's shell."""

    @abstractmethod
    def native_path(self, path: str) -> str:
        """Translate a harbor-supplied POSIX path to this OS."""

    def join(self, *parts: str) -> str:
        head = parts[0].rstrip("/\\")
        tail = self.sep.join(part.strip("/\\") for part in parts[1:])
        return f"{head}{self.sep}{tail}" if tail else head

    # ---------------------------------------------------------- commands

    @abstractmethod
    def wrap(self, script: str) -> str:
        """Turn a script body into what cua-server's run_command should get."""

    @abstractmethod
    def compose(
        self,
        command: str,
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        user: str | None,
    ) -> str:
        """Fold cwd / env / user into one script body."""

    @abstractmethod
    def privileged(self, script: str) -> str:
        """Run ``script``, escalating only if the unprivileged attempt fails."""

    @abstractmethod
    def chain(self, steps: list[str]) -> str:
        """Run steps in order, stopping at the first failure and keeping its code.

        The exit code must be the *failing* step's. A trailing best-effort
        cleanup must never be part of the chain: `a && b ; rm -f x` exits with
        rm's status, which silently turns a failed extraction into success."""

    @abstractmethod
    def make_dirs(self, paths: list[str], *, world_writable: bool) -> str:
        """Create directories, optionally making them writable by everyone."""

    @abstractmethod
    def remove(self, path: str) -> str: ...

    @abstractmethod
    def dir_has_content(self, path: str) -> str:
        """Exit 0 when ``path`` is a directory containing something."""

    @abstractmethod
    def dir_exists_or(self, path: str, code: int) -> str:
        """Exit ``code`` when ``path`` is not a directory; otherwise continue."""

    @abstractmethod
    def free_space_at_least(self, path: str, minimum_bytes: int) -> str:
        """Exit 0 only when ``path`` has at least ``minimum_bytes`` free."""

    @abstractmethod
    def decode_base64(self, staging_prefix: str, target: str) -> str:
        """Reassemble numbered base64 chunks into ``target``, then delete them."""

    @abstractmethod
    def concat_chunks(self, staging_prefix: str, target: str) -> str:
        """Reassemble numbered *binary* chunks into ``target``, then delete them.

        The sibling of :meth:`decode_base64` for transports that carry bytes.
        Some remote filesystem APIs reject a single request body above ~59MB,
        so a large file goes up as parts and is joined here -- no base64, which
        would only cost a third more bytes for nothing.
        """

    @abstractmethod
    def unpack(self, archive: str, target: str, *, remove_archive: bool) -> str: ...

    @abstractmethod
    def unpack_zip(self, archive: str, target: str) -> str:
        """Extract a ``.zip`` into ``target``.

        Separate from :meth:`unpack` because linux ``tar`` cannot read zip, and
        because a zip whose members sit at its root expands straight into
        ``target`` rather than a wrapper directory.
        """

    @abstractmethod
    def pack(self, source_dir: str, archive: str) -> str: ...

    @abstractmethod
    def make_executable(self, directory: str) -> str | None:
        """Mark files executable, or None where the concept does not exist."""

    @abstractmethod
    def detached(self, job_dir: str, script: str) -> DetachedJob: ...

    @abstractmethod
    def kill_matching(self, needle: str) -> str: ...


class PosixShell(ShellDialect):
    os_type = "linux"
    sep = "/"
    temp_dir = "/tmp"

    def __init__(self, shell: str = "bash", cua_user: str = "user"):
        self._shell = shell
        self._cua_user = cua_user

    def quote(self, value: str) -> str:
        return shlex.quote(value)

    def native_path(self, path: str) -> str:
        return path

    def wrap(self, script: str) -> str:
        return f"{self._shell} -c {shlex.quote(script)}"

    def compose(self, command, *, cwd, env, user) -> str:
        pieces: list[str] = []
        if cwd:
            pieces.append(f"cd {self.quote(cwd)}")
        if env:
            exports = " ".join(
                f"{key}={self.quote(str(value))}" for key, value in env.items()
            )
            pieces.append(f"export {exports}")
        pieces.append(command)
        script = " && ".join(pieces)

        if user is not None and str(user) != self._cua_user:
            # The cua-server account may differ from the user requested by an
            # agent installer. sudo is non-interactive on purpose: a
            # password prompt would hang the trial rather than fail it.
            quoted = shlex.quote(script)
            target = shlex.quote(str(user))
            script = (
                f'if [ "$(id -un)" = {target} ]; then {self._shell} -c {quoted}; '
                f"elif command -v sudo >/dev/null 2>&1; then "
                f"sudo -n -H -u {target} {self._shell} -c {quoted}; "
                f"else echo 'cannot switch to user {user}: no sudo' >&2; exit 127; fi"
            )
        return script

    def privileged(self, script: str) -> str:
        quoted = shlex.quote(script)
        return f"{self._shell} -c {quoted} || sudo -n {self._shell} -c {quoted}"

    def chain(self, steps: list[str]) -> str:
        return " && ".join(steps)

    def make_dirs(self, paths: list[str], *, world_writable: bool) -> str:
        joined = " ".join(self.quote(path) for path in paths)
        script = f"mkdir -p {joined}"
        if world_writable:
            script += f" && chmod 777 {joined}"
        return script

    def remove(self, path: str) -> str:
        return f"rm -rf {self.quote(path)}"

    def dir_has_content(self, path: str) -> str:
        quoted = self.quote(path)
        return f'[ -d {quoted} ] && [ -n "$(ls -A {quoted} 2>/dev/null)" ]'

    def dir_exists_or(self, path: str, code: int) -> str:
        return f"[ -d {self.quote(path)} ] || exit {code}"

    def free_space_at_least(self, path: str, minimum_bytes: int) -> str:
        return (
            f"test $(df -B1 --output=avail {self.quote(path)} | tail -n1) "
            f"-ge {minimum_bytes}"
        )

    def decode_base64(self, staging_prefix: str, target: str) -> str:
        prefix = self.quote(staging_prefix)
        return (
            f"cat {prefix}* | tr -d '\\n' | base64 -d > {self.quote(target)} "
            f"&& rm -f {prefix}*"
        )

    def concat_chunks(self, staging_prefix: str, target: str) -> str:
        # `&&`, never `;`: cleanup must not hide a failed concatenation from
        # callers that rely on the command return code.
        prefix = self.quote(staging_prefix)
        return f"cat {prefix}* > {self.quote(target)} && rm -f {prefix}*"

    def unpack(self, archive: str, target: str, *, remove_archive: bool) -> str:
        script = (
            f"mkdir -p {self.quote(target)} "
            f"&& tar -xf {self.quote(archive)} -C {self.quote(target)}"
        )
        if remove_archive:
            script += f"; rc=$?; rm -f {self.quote(archive)}; exit $rc"
        return script

    def unpack_zip(self, archive: str, target: str) -> str:
        return (
            f"mkdir -p {self.quote(target)} "
            f"&& unzip -o {self.quote(archive)} -d {self.quote(target)}"
        )

    def pack(self, source_dir: str, archive: str) -> str:
        return f"tar -czf {self.quote(archive)} -C {self.quote(source_dir)} ."

    def make_executable(self, directory: str) -> str:
        return f"find {self.quote(directory)} -type f -exec chmod +x {{}} +"

    def detached(self, job_dir: str, script: str) -> DetachedJob:
        cmd_file = f"{job_dir}/cmd.sh"
        supervisor_file = f"{job_dir}/supervisor.py"
        out_file, err_file = f"{job_dir}/out", f"{job_dir}/err"
        rc_file, done_file = f"{job_dir}/rc", f"{job_dir}/done"
        supervisor = (
            f"/usr/bin/python3 {self.quote(supervisor_file)} {self.quote(job_dir)}"
        )
        return DetachedJob(
            files=((cmd_file, script + "\n"), (supervisor_file, SUPERVISOR_SOURCE)),
            make_dir=f"install -d -m 0700 {self.quote(job_dir)}",
            launch=f"{supervisor} launch {self.quote(self._shell)}",
            done_check=(
                f"[ -f {self.quote(done_file)} ] && echo __DONE__ || echo __WAIT__"
            ),
            cleanup=f"rm -rf {self.quote(job_dir)}",
            out_file=out_file,
            err_file=err_file,
            rc_file=rc_file,
            terminate=f"{supervisor} stop",
            exit_check=f"{supervisor} status",
            heartbeat=f"{supervisor} heartbeat",
        )

    def kill_matching(self, needle: str) -> str:
        return f"pkill -f {self.quote(needle)}"


class WindowsShell(ShellDialect):
    """PowerShell, shipped base64'd so cmd.exe cannot touch the quoting.

    Every command this returns is ``powershell -NoProfile -EncodedCommand
    <base64 of UTF-16LE>``, so an intermediate cmd.exe cannot reinterpret nested
    PowerShell quoting.
    """

    os_type = "windows"
    sep = "\\"
    temp_dir = WINDOWS_TEMP

    def quote(self, value: str) -> str:
        # PowerShell single-quoted strings do not interpolate; '' escapes '.
        return "'" + str(value).replace("'", "''") + "'"

    def native_path(self, path: str) -> str:
        """``/logs/agent`` -> ``C:\\logs\\agent``; leave real windows paths alone.

        Harbor hands out rooted POSIX paths on every platform, so this is the
        seam that keeps ``EnvironmentPaths`` working without a windows branch in
        the trial code.
        """
        text = str(path)
        if len(text) >= 2 and text[1] == ":":
            return text.replace("/", "\\")
        if text.startswith("/"):
            return WINDOWS_SYSTEM_DRIVE + text.replace("/", "\\")
        return text.replace("/", "\\")

    def wrap(self, script: str) -> str:
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return f"powershell -NoProfile -EncodedCommand {encoded}"

    def compose(self, command, *, cwd, env, user) -> str:
        pieces: list[str] = []
        if cwd:
            pieces.append(
                f"Set-Location -LiteralPath {self.quote(self.native_path(cwd))}"
            )
        for key, value in (env or {}).items():
            pieces.append(f"$env:{key} = {self.quote(str(value))}")
        pieces.append(command)
        # A native command's failure lives in $LASTEXITCODE; without this the
        # script exits 0 and a failed install reads as a success.
        pieces.append("if ($LASTEXITCODE) { exit $LASTEXITCODE }")
        return "\n".join(pieces)

    def privileged(self, script: str) -> str:
        # No sudo equivalent makes sense unattended. The guest image must run
        # cua-server with the privileges it needs; a UAC prompt would hang.
        return script

    def chain(self, steps: list[str]) -> str:
        # PowerShell has no `&&` before 7.0 and the images ship Windows
        # PowerShell 5.1, so each step exits on its own failure instead.
        parts: list[str] = []
        for step in steps:
            parts.append(step)
            parts.append("if ($LASTEXITCODE) { exit $LASTEXITCODE }")
        return "\n".join(parts)

    def make_dirs(self, paths: list[str], *, world_writable: bool) -> str:
        # world_writable has no NTFS analogue worth emulating -- the account
        # cua-server runs as owns what it creates.
        return "\n".join(
            f"New-Item -ItemType Directory -Force -Path "
            f"{self.quote(self.native_path(path))} | Out-Null"
            for path in paths
        )

    def remove(self, path: str) -> str:
        return (
            f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue "
            f"-LiteralPath {self.quote(self.native_path(path))}"
        )

    def dir_has_content(self, path: str) -> str:
        quoted = self.quote(self.native_path(path))
        return (
            f"if ((Test-Path -LiteralPath {quoted} -PathType Container) -and "
            f"(Get-ChildItem -LiteralPath {quoted} -Force)) {{ exit 0 }} "
            f"else {{ exit 1 }}"
        )

    def dir_exists_or(self, path: str, code: int) -> str:
        quoted = self.quote(self.native_path(path))
        return (
            f"if (-not (Test-Path -LiteralPath {quoted} -PathType Container)) "
            f"{{ exit {code} }}"
        )

    def free_space_at_least(self, path: str, minimum_bytes: int) -> str:
        # Keyed on the drive letter: Win32_LogicalDisk is per volume, and a
        # harbor path like /logs maps onto the system drive.
        drive = self.native_path(path)[:2] or WINDOWS_SYSTEM_DRIVE
        return (
            f"$v = Get-CimInstance Win32_LogicalDisk -Filter \"DeviceID='{drive}'\"; "
            f"if ([int64]$v.FreeSpace -lt {minimum_bytes}) {{ exit 1 }}"
        )

    def decode_base64(self, staging_prefix: str, target: str) -> str:
        native_target = self.native_path(target)
        native_prefix = self.native_path(staging_prefix)
        parent = native_prefix.rsplit("\\", 1)[0]
        leaf = native_prefix.rsplit("\\", 1)[1]
        return "\n".join(
            [
                (
                    f"$parts = Get-ChildItem -LiteralPath {self.quote(parent)} "
                    f"-Filter {self.quote(leaf + '*')} | Sort-Object Name"
                ),
                (
                    "$b64 = ($parts | ForEach-Object { "
                    "[IO.File]::ReadAllText($_.FullName) }) -join ''"
                ),
                (
                    f"[IO.File]::WriteAllBytes({self.quote(native_target)}, "
                    "[Convert]::FromBase64String($b64.Trim()))"
                ),
                "$parts | Remove-Item -Force",
            ]
        )

    def concat_chunks(self, staging_prefix: str, target: str) -> str:
        native_target = self.native_path(target)
        native_prefix = self.native_path(staging_prefix)
        parent, leaf = native_prefix.rsplit("\\", 1)
        # Streamed, not read-all-then-join: these parts exist precisely because
        # the file is large, and buffering every one of them would defeat the
        # chunking. Sort-Object Name is why the caller zero-pads the index.
        return "\n".join(
            [
                (
                    f"$parts = Get-ChildItem -LiteralPath {self.quote(parent)} "
                    f"-Filter {self.quote(leaf + '*')} | Sort-Object Name"
                ),
                f"$out = [IO.File]::Create({self.quote(native_target)})",
                "try {",
                "  foreach ($p in $parts) {",
                "    $in = [IO.File]::OpenRead($p.FullName)",
                "    try { $in.CopyTo($out) } finally { $in.Dispose() }",
                "  }",
                "} finally { $out.Dispose() }",
                "$parts | Remove-Item -Force",
            ]
        )

    def unpack(self, archive: str, target: str, *, remove_archive: bool) -> str:
        native_archive = self.native_path(archive)
        native_target = self.native_path(target)
        # tar.exe (bsdtar) ships in modern Windows and reads .tar.gz directly,
        # where 7-Zip would need two passes.
        lines = [
            (
                "New-Item -ItemType Directory -Force -Path "
                f"{self.quote(native_target)} | Out-Null"
            ),
            (
                f"tar.exe -xf {self.quote(native_archive)} -C "
                f"{self.quote(native_target)}"
            ),
            "$rc = $LASTEXITCODE",
        ]
        if remove_archive:
            lines.append(
                f"Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath "
                f"{self.quote(native_archive)}"
            )
        lines.append("exit $rc")
        return "\n".join(lines)

    def unpack_zip(self, archive: str, target: str) -> str:
        native_archive = self.native_path(archive)
        native_target = self.native_path(target)
        # tar.exe (bsdtar) reads .zip directly on modern Windows, so the same
        # tool serves both archive kinds here. No trailing `exit`: this is only
        # ever run inside chain(), which appends its own $LASTEXITCODE check, and
        # a self-exit would terminate the chain before its later steps.
        return "\n".join(
            [
                (
                    "New-Item -ItemType Directory -Force -Path "
                    f"{self.quote(native_target)} | Out-Null"
                ),
                (
                    f"tar.exe -xf {self.quote(native_archive)} -C "
                    f"{self.quote(native_target)}"
                ),
            ]
        )

    def pack(self, source_dir: str, archive: str) -> str:
        return "\n".join(
            [
                (
                    f"tar.exe -czf {self.quote(self.native_path(archive))} -C "
                    f"{self.quote(self.native_path(source_dir))} ."
                ),
                "exit $LASTEXITCODE",
            ]
        )

    def make_executable(self, directory: str) -> None:
        # NTFS has no POSIX execute bit.
        return None

    def detached(self, job_dir: str, script: str) -> DetachedJob:
        native_dir = self.native_path(job_dir)
        cmd_file = f"{native_dir}\\cmd.ps1"
        wrap_file = f"{native_dir}\\wrap.ps1"
        out_file, err_file = f"{native_dir}\\out", f"{native_dir}\\err"
        rc_file, done_file = f"{native_dir}\\rc", f"{native_dir}\\done"
        run_lock = f"{native_dir}\\run.lock"

        # Start-Process is what survives the launching request ending: the child
        # must not be a job of the connection that started it.
        wrapper = "\n".join(
            [
                "try {",
                (
                    f"  New-Item -ItemType Directory -Path {self.quote(run_lock)} "
                    "-ErrorAction Stop | Out-Null"
                ),
                "} catch { exit 0 }",
                "$ErrorActionPreference = 'Continue'",
                (
                    f"& powershell -NoProfile -File {self.quote(cmd_file)} "
                    f"> {self.quote(out_file)} 2> {self.quote(err_file)}"
                ),
                f"Set-Content -LiteralPath {self.quote(rc_file)} -Value $LASTEXITCODE",
                f"New-Item -ItemType File -Force -Path {self.quote(done_file)} | Out-Null",
            ]
        )
        launch = (
            "Start-Process -FilePath 'powershell' -WindowStyle Hidden "
            "-ArgumentList @('-NoProfile', '-File', "
            f"{self.quote(wrap_file)})"
        )
        done_check = (
            f"if (Test-Path -LiteralPath {self.quote(done_file)}) "
            "{ '__DONE__' } else { '__WAIT__' }"
        )
        return DetachedJob(
            files=((cmd_file, script + "\n"), (wrap_file, wrapper)),
            make_dir=(
                f"New-Item -ItemType Directory -Force -Path "
                f"{self.quote(native_dir)} | Out-Null"
            ),
            launch=launch,
            done_check=done_check,
            cleanup=(
                f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue "
                f"-LiteralPath {self.quote(native_dir)}"
            ),
            out_file=out_file,
            err_file=err_file,
            rc_file=rc_file,
        )

    def kill_matching(self, needle: str) -> str:
        return (
            "Get-CimInstance Win32_Process | Where-Object "
            f"{{ $_.CommandLine -like {self.quote('*' + needle + '*')} }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue }"
        )


def for_os(
    os_type: str, *, shell: str = "bash", cua_user: str = "user"
) -> ShellDialect:
    normalized = (os_type or "linux").strip().lower()
    if normalized == "linux":
        return PosixShell(shell=shell, cua_user=cua_user)
    if normalized in {"windows", "win"}:
        return WindowsShell()
    raise ValueError(f"unsupported os_type {os_type!r}; expected 'linux' or 'windows'")
