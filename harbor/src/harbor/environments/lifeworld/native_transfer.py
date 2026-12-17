"""Persona files travel through native guest operations or its frozen snapshot."""

import base64
import json
import io
from pathlib import Path
import shlex
import tarfile
import tempfile

from .file_artifacts import GUEST_READER, GUEST_DISCOVERER


class NativePersonaTransfer:
    def __init__(self, environment):
        self.environment = environment

    async def command(self, script, *, trusted=False):
        # The browser profile is private to trusted desktop applications: the
        # guest kernel denies it to agent `work` processes. Authored browser
        # History/Bookmarks are applied before the Agent starts, as controller
        # work; every other overlay keeps the ordinary persona boundary.
        if trusted:
            result = await self.environment.exec(
                script, timeout_sec=300, unrestricted_work=True
            )
        else:
            result = await self.environment.exec(script, timeout_sec=300)
        if result.return_code:
            raise RuntimeError(
                "native file operation failed: " + (result.stderr or "")[-500:]
            )
        return result.stdout or ""

    async def upload_file(self, source_path, target_path):
        await self._upload_file(source_path, target_path, exclusive=False)

    async def _upload_file(self, source_path, target_path, *, exclusive):
        data = Path(source_path).read_bytes()
        await self.command(f"mkdir -p -- {shlex.quote(str(Path(target_path).parent))}")
        # Linux limits each argv string to 128 KiB, independently of ARG_MAX.
        for offset in range(0, max(len(data), 1), 32 * 1024):
            block = base64.b64encode(data[offset : offset + 32 * 1024]).decode()
            flags = (
                "os.O_APPEND"
                if offset
                else "os.O_CREAT|" + ("os.O_EXCL" if exclusive else "os.O_TRUNC")
            )
            code = (
                "import os,base64; "
                f"fd=os.open({target_path!r},os.O_WRONLY|os.O_NOFOLLOW|{flags},0o644); "
                f"stream=os.fdopen(fd,'wb');stream.write(base64.b64decode({block!r}));stream.close()"
            )
            await self.command("python3 -c " + shlex.quote(code))

    async def apply_overlay(self, entries):
        source = Path(__file__).with_name("overlay_writer.py").read_text()
        from harbor_cua.guest_paths import BROWSER_PROFILE

        browser = BROWSER_PROFILE.rstrip("/") + "/"
        pending = []
        trusted = False
        size = 2

        async def flush():
            nonlocal trusted
            if pending:
                script = shlex.join(
                    ["python3", "-I", "-c", source, "[" + ",".join(pending) + "]"]
                )
                if trusted:
                    await self.command(script, trusted=True)
                else:
                    await self.command(script)
                pending.clear()
                trusted = False

        for entry in entries:
            data = (
                b"" if entry["op"] == "remove" else Path(entry["source"]).read_bytes()
            )
            for offset in range(0, max(1, len(data)), 16 * 1024):
                block = {key: value for key, value in entry.items() if key != "source"}
                is_browser = str(entry["target"]).startswith(browser)
                block.update(
                    # Browser profile files are replaced in place: trashing them
                    # would leave the profile's own files in the persona's Trash.
                    trash=offset == 0
                    and entry["op"] in {"remove", "replace"}
                    and not is_browser,
                    first=offset == 0,
                    last=offset + 16 * 1024 >= len(data),
                    data=base64.b64encode(data[offset : offset + 16 * 1024]).decode(),
                )
                encoded = json.dumps(block, ensure_ascii=True, separators=(",", ":"))
                # Bound the whole shell argument, including quoting and source,
                # below Linux's per-argument limit. Never retry a partial batch.
                if size + len(encoded) > 48 * 1024 or (pending and is_browser != trusted):
                    await flush()
                    size = 2
                trusted = is_browser
                pending.append(encoded)
                size += len(encoded) + 1
        await flush()

    async def upload_dir(self, source_dir, target_dir):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "upload.tar"
            with tarfile.open(archive, "w") as stream:
                stream.add(source_dir, arcname=".")
            remote = "/tmp/upload-" + archive.parent.name + ".tar"
            await self.upload_file(archive, remote)
            try:
                await self.command(
                    "mkdir -p -- "
                    + shlex.quote(target_dir)
                    + "; tar -xf "
                    + shlex.quote(remote)
                    + " -C "
                    + shlex.quote(target_dir)
                )
            finally:
                await self.command("rm -f -- " + shlex.quote(remote))

    async def snapshot_file(self, path, maximum):
        if self.environment._native_terminal:
            result = await self.environment._native.snapshot_file(path, maximum)
            return result["file"]
        command = shlex.join(
            ["/usr/bin/python3", "-I", "-c", GUEST_READER, path, str(maximum)]
        )
        return json.loads(await self.command(command))

    async def discover_files(self, path, policy):
        if self.environment._native_terminal:
            result = await self.environment._native.snapshot_discover(path, policy)
            return result["listing"]
        command = shlex.join(
            [
                "/usr/bin/python3",
                "-I",
                "-c",
                GUEST_DISCOVERER,
                path,
                json.dumps(policy, separators=(",", ":")),
            ]
        )
        return json.loads(await self.command(command))

    async def read_file_range(self, path, *, offset, length):
        if self.environment._native_terminal:
            result = await self.snapshot_file(path, 64 * 1024 * 1024)
            if result["status"] == "missing":
                raise FileNotFoundError(path)
            if result["status"] != "captured":
                raise RuntimeError("native file is unavailable: " + result["status"])
            return base64.b64decode(result["data"], validate=True)[
                offset : offset + length
            ]
        return await self.environment.cua.read_bytes(path, offset=offset, length=length)

    async def download_file(self, source_path, target_path):
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as stream:
            offset = 0
            while True:
                data = await self.read_file_range(
                    source_path, offset=offset, length=4 * 1024 * 1024
                )
                stream.write(data)
                offset += len(data)
                if len(data) < 4 * 1024 * 1024:
                    break

    async def download_dir(self, source_path, target_path):
        if self.environment._native_terminal:
            response = await self.environment._native.snapshot_directory(source_path)
            archive = response["archive"]
            if not archive["exists"]:
                raise FileNotFoundError(source_path)
            data = base64.b64decode(archive["data_b64"], validate=True)
        else:
            data = base64.b64decode(
                await self.command(
                    "set -o pipefail; tar -czf - -C "
                    + shlex.quote(source_path)
                    + " . | base64 -w0"
                ),
                validate=True,
            )
        target = Path(target_path)
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            archive.extractall(target, filter="data")
