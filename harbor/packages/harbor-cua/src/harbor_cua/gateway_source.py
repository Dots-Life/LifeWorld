"""Prepare a pinned dots-litellm and cc-tito bundle inside a CUA sandbox.

The NEX ImageVolume remains the immutable Python/dependency layer.  This module
overlays both gateway implementations after the sandbox command plane is
available, then invokes the launcher owned by cc-tito.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shlex
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlsplit

import yaml

from harbor.environments.base import ExecResult

SOURCE_ROOT = "/tmp/dots-gateway-source"
SOURCE_ARCHIVE = "/tmp/dots-gateway-source.tar.gz"
SOURCE_STAGE = "/tmp/.dots-gateway-source-stage"
GIT_ASKPASS = "/tmp/.harbor-gateway-git-askpass"
PYTHON_WRAPPER = "/tmp/.harbor-gateway-python"
MOUNT_ONLY_ENTRYPOINT = "/run/proxy/usr/bin/true"
LAUNCHER = ".harbor-cc-tito/integrations/cua/mounted-launcher.sh"
DOTS_REVISION_FILE = ".harbor-revision"
CC_TITO_REVISION_FILE = ".harbor-cc-tito-revision"
CC_TITO_ROOT = ".harbor-cc-tito"
_DOTS_REQUIRED_FILES = ("litellm/__init__.py",)
_BUNDLE_REQUIRED_FILES = (
    *_DOTS_REQUIRED_FILES,
    LAUNCHER,
    f"{CC_TITO_ROOT}/integrations/cua/litellm.yaml",
    f"{CC_TITO_ROOT}/integrations/cua/context_policy.py",
    f"{CC_TITO_ROOT}/proxy_serving.py",
    f"{CC_TITO_ROOT}/global_types.py",
    f"{CC_TITO_ROOT}/proxy_core/bypass_mode.py",
    DOTS_REVISION_FILE,
    CC_TITO_REVISION_FILE,
)
_FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
_SAFE_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


class _Sandbox(Protocol):
    async def upload_file(self, source_path: Path | str, target_path: str) -> None: ...

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
        suppress_stdout: bool | None = None,
    ) -> ExecResult: ...


@dataclass(frozen=True)
class GatewaySource:
    """One validated dynamic gateway source selection."""

    revision: str
    cc_tito_revision: str | None = None
    archive: Path | None = None
    git_url: str | None = None
    git_ref: str | None = None
    archive_sha256: str | None = None
    git_token: str | None = field(default=None, repr=False, compare=False)
    request_timeout_sec: int | None = None

    def __post_init__(self) -> None:
        if self.request_timeout_sec is not None and (
            isinstance(self.request_timeout_sec, bool)
            or not isinstance(self.request_timeout_sec, int)
            or self.request_timeout_sec <= 0
        ):
            raise ValueError(
                "model_gateway_request_timeout_sec must be a positive integer"
            )

    @property
    def mode(self) -> str:
        return "archive" if self.archive is not None else "git"

    @classmethod
    def from_options(
        cls, options: dict[str, Any], *, profile: str
    ) -> GatewaySource | None:
        archive_value = options.get("model_gateway_source_archive")
        git_url_value = str(options.get("model_gateway_git_url") or "").strip()
        if not archive_value and not git_url_value:
            if options.get("model_gateway_request_timeout_sec") is not None:
                raise ValueError(
                    "Gateway timeout override requires a dynamic source archive"
                )
            return None
        if archive_value and git_url_value:
            raise ValueError(
                "model_gateway_source_archive and model_gateway_git_url are mutually exclusive"
            )
        if profile != "rollout":
            raise ValueError(
                "dynamic dots-litellm source currently supports rollout only"
            )
        if git_url_value:
            raise ValueError(
                "dynamic Git gateway source cannot provide the required cc-tito "
                "checkout; pass both local checkouts or a prebuilt gateway bundle"
            )

        if archive_value:
            archive = Path(archive_value).expanduser().resolve()
            revision, cc_tito_revision = _validate_archive(archive)
            requested_revision = str(
                options.get("model_gateway_source_revision") or ""
            ).strip()
            if requested_revision and requested_revision != revision:
                raise ValueError(
                    "model_gateway_source_revision does not match the bundle"
                )
            requested_cc_revision = str(
                options.get("model_gateway_cc_tito_revision") or ""
            ).strip()
            if requested_cc_revision and requested_cc_revision != cc_tito_revision:
                raise ValueError(
                    "model_gateway_cc_tito_revision does not match the bundle"
                )
            return cls(
                revision=revision,
                cc_tito_revision=cc_tito_revision,
                archive=archive,
                archive_sha256=_sha256(archive),
                request_timeout_sec=options.get("model_gateway_request_timeout_sec"),
            )

        revision = str(options.get("model_gateway_source_revision") or "").strip()
        if not _FULL_COMMIT.fullmatch(revision):
            raise ValueError(
                "model_gateway_source_revision must be a full lowercase 40-character commit"
            )
        _validate_git_url(git_url_value)
        git_ref = str(options.get("model_gateway_git_ref") or revision).strip()
        if (
            not _SAFE_GIT_REF.fullmatch(git_ref)
            or ".." in git_ref
            or git_ref.endswith("/")
        ):
            raise ValueError("model_gateway_git_ref is not a safe Git ref")
        return cls(
            revision=revision,
            git_url=git_url_value,
            git_ref=git_ref,
            git_token=options.get("model_gateway_git_token"),
        )

    async def prepare_and_start(self, sandbox: _Sandbox) -> None:
        if self.archive is None:
            raise ValueError("dynamic gateway source requires a dual-checkout archive")
        await self._prepare_archive(sandbox)
        if self.request_timeout_sec is not None:
            await self._apply_timeout_override(sandbox)
        launcher_env = None
        if not _archive_launcher_manages_image_loader(self.archive):
            await self._prepare_python_wrapper(sandbox)
            launcher_env = {"DOTS_GATEWAY_PYTHON_BIN": PYTHON_WRAPPER}
        try:
            await _exec_checked(
                sandbox,
                f"bash {shlex.quote(f'{SOURCE_ROOT}/{LAUNCHER}')}",
                timeout_sec=120,
                suppress_stdout=False,
                env=launcher_env,
                operation="start dynamic dots-litellm gateway",
            )
            if self.request_timeout_sec is not None:
                # Uploading directly into /logs/agent can reset its directory
                # permissions in NEX. Copy after the launcher owns log setup.
                await _exec_checked(
                    sandbox,
                    "cp /tmp/harbor-gateway-timeout-override.json "
                    "/logs/agent/gateway-timeout-override.json",
                    timeout_sec=30,
                    operation="record gateway timeout override",
                )
        except RuntimeError as exc:
            diagnostics = await sandbox.exec(
                "for log in /logs/agent/gateway-launcher.log "
                "/logs/agent/cc-tito.log /logs/agent/litellm.log; do "
                'if test -f "$log"; then echo "--- $log ---"; tail -160 "$log"; fi; '
                "done; true",
                user="root",
                timeout_sec=30,
                suppress_stdout=False,
            )
            detail = (diagnostics.stdout or diagnostics.stderr or "").strip()
            if detail:
                raise RuntimeError(f"{exc}\nGateway diagnostics:\n{detail}") from exc
            raise

    async def _apply_timeout_override(self, sandbox: _Sandbox) -> None:
        """Override only the extracted YAML, retaining the immutable source archive."""
        assert self.archive is not None and self.request_timeout_sec is not None
        relative = ".harbor-cc-tito/integrations/cua/litellm.yaml"
        with tarfile.open(self.archive, "r:gz") as archive:
            member = archive.getmember(relative)
            if member.size > 1024 * 1024:
                raise ValueError("Gateway configuration exceeds 1 MiB")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("Gateway configuration is unreadable")
            original = stream.read()
        effective = render_timeout_override(original, self.request_timeout_sec)
        audit = {
            "source_revision": self.revision,
            "source_archive_sha256": self.archive_sha256,
            "config_path": f"{SOURCE_ROOT}/{relative}",
            "original_config_sha256": hashlib.sha256(original).hexdigest(),
            "effective_config_sha256": hashlib.sha256(effective).hexdigest(),
            "timeout": self.request_timeout_sec,
            "stream_timeout": self.request_timeout_sec,
        }
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "gateway.yaml"
            config_path.write_bytes(effective)
            await sandbox.upload_file(config_path, f"{SOURCE_ROOT}/{relative}")
            audit_path = Path(directory) / "gateway-timeout-override.json"
            audit_path.write_text(json.dumps(audit, indent=2) + "\n")
            await sandbox.upload_file(
                audit_path, "/tmp/harbor-gateway-timeout-override.json"
            )

    async def _prepare_python_wrapper(self, sandbox: _Sandbox) -> None:
        """Run ImageVolume Python with its own loader and libc.

        Benchmark task images can have an older glibc than the mounted gateway
        ImageVolume. Invoking the mounted Python directly would then use the
        task image's loader and fail before Python starts. Keep the pinned
        gateway checkout unchanged and select the ImageVolume runtime through
        a small host-independent wrapper instead.
        """
        wrapper = """#!/bin/sh
set -eu
image_root=${DOTS_GATEWAY_IMAGE_ROOT:-/run/proxy}
python_home=${DOTS_GATEWAY_PYTHON_HOME:-}
if [ -z "$python_home" ]; then
    if [ -x "$image_root/opt/dots-gateway-python/bin/python3.12" ]; then
        python_home="$image_root/opt/dots-gateway-python"
    else
        python_home="$image_root/usr/local"
    fi
fi
# lib64/ld-linux may be an absolute symlink into the desktop image.
# Keep the loader and libraries from the same mounted ImageVolume.
loader=${DOTS_GATEWAY_LOADER:-$image_root/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2}
if [ ! -x "$loader" ]; then
    echo "Gateway image loader is missing or not executable: $loader" >&2
    exit 1
fi
image_root_real=$(readlink -f -- "$image_root")
loader_real=$(readlink -f -- "$loader")
case "$loader_real" in
    "$image_root_real"/*) ;;
    *)
        echo "Gateway loader resolves outside mounted image: $loader -> $loader_real" >&2
        exit 1
        ;;
esac
library_path=${DOTS_GATEWAY_LIBRARY_PATH:-$python_home/lib:$image_root/lib/x86_64-linux-gnu:$image_root/usr/lib/x86_64-linux-gnu}
exec "$loader_real" --library-path "$library_path" "$python_home/bin/python3.12" "$@"
"""
        await _exec_checked(
            sandbox,
            f"umask 077 && printf %s {shlex.quote(wrapper)} >{PYTHON_WRAPPER} "
            f"&& chmod 0700 {PYTHON_WRAPPER}",
            timeout_sec=30,
            operation="prepare dynamic gateway Python wrapper",
        )

    async def _prepare_archive(self, sandbox: _Sandbox) -> None:
        assert self.archive is not None and self.archive_sha256 is not None
        assert self.cc_tito_revision is not None
        await _exec_checked(
            sandbox,
            f"rm -rf {SOURCE_STAGE} {SOURCE_ROOT} && rm -f {SOURCE_ARCHIVE} && mkdir -p /tmp",
            timeout_sec=30,
            operation="clear dynamic gateway staging paths",
        )
        await sandbox.upload_file(self.archive, SOURCE_ARCHIVE)
        expected = shlex.quote(self.archive_sha256)
        revision = shlex.quote(self.revision)
        command = (
            f"test \"$(sha256sum {SOURCE_ARCHIVE} | cut -d' ' -f1)\" = {expected} && "
            f"mkdir -p {SOURCE_STAGE} && "
            f"tar -xzf {SOURCE_ARCHIVE} -C {SOURCE_STAGE} && "
            + " && ".join(
                f"test -f {shlex.quote(f'{SOURCE_STAGE}/{name}')}"
                for name in _BUNDLE_REQUIRED_FILES
            )
            + f' && test "$(cat {SOURCE_STAGE}/{DOTS_REVISION_FILE})" = {revision}'
            + (
                f' && test "$(cat {SOURCE_STAGE}/{CC_TITO_REVISION_FILE})" = '
                f"{shlex.quote(self.cc_tito_revision)}"
            )
            + f" && mv {SOURCE_STAGE} {SOURCE_ROOT} && rm -f {SOURCE_ARCHIVE}"
        )
        await _exec_checked(
            sandbox,
            command,
            timeout_sec=180,
            operation="extract dynamic gateway source",
        )

    async def _prepare_git(self, sandbox: _Sandbox) -> None:
        assert self.git_url is not None and self.git_ref is not None
        if not self.git_token:
            raise ValueError("dynamic gateway Git source requires a token")
        askpass_script = """#!/bin/sh
case "$1" in
  *Username*) printf '%s\\n' oauth2 ;;
  *) printf '%s\\n' "${GIT_TOKEN:?GIT_TOKEN is required}" ;;
esac
"""
        write_askpass = (
            f"umask 077 && printf %s {shlex.quote(askpass_script)} >{GIT_ASKPASS} "
            f"&& chmod 700 {GIT_ASKPASS}"
        )
        await _exec_checked(
            sandbox,
            f"rm -rf {SOURCE_STAGE} {SOURCE_ROOT} && rm -f {GIT_ASKPASS} && "
            f"mkdir -p {SOURCE_STAGE} && {write_askpass} && "
            f"cd {SOURCE_STAGE} && git init -q && "
            f"git remote add origin {shlex.quote(self.git_url)} && "
            f"GIT_TERMINAL_PROMPT=0 GIT_ASKPASS={GIT_ASKPASS} "
            f"git fetch -q --depth=1 origin {shlex.quote(self.git_ref)} && "
            "git checkout -q --detach FETCH_HEAD && "
            f'test "$(git rev-parse HEAD)" = {shlex.quote(self.revision)} && '
            + " && ".join(
                f"test -f {shlex.quote(f'{SOURCE_STAGE}/{name}')}"
                for name in _DOTS_REQUIRED_FILES
            )
            + f" && rm -rf {SOURCE_STAGE}/.git && "
            f"printf '%s\\n' {shlex.quote(self.revision)} >"
            f"{SOURCE_STAGE}/{DOTS_REVISION_FILE} && "
            f"mv {SOURCE_STAGE} {SOURCE_ROOT}; status=$?; rm -f {GIT_ASKPASS}; exit $status",
            timeout_sec=600,
            suppress_stdout=False,
            env={"GIT_TOKEN": self.git_token},
            operation="fetch dynamic gateway source",
        )

    def runtime_metadata(self) -> dict[str, str]:
        metadata = {
            "model_gateway_source_mode": self.mode,
            "model_gateway_source_revision": self.revision,
        }
        if self.cc_tito_revision is not None:
            metadata["model_gateway_cc_tito_revision"] = self.cc_tito_revision
        if self.archive_sha256:
            metadata["model_gateway_source_archive_sha256"] = self.archive_sha256
        if self.request_timeout_sec is not None:
            metadata["model_gateway_request_timeout_sec"] = str(
                self.request_timeout_sec
            )
        return metadata


def package_gateway_bundle(
    dots_checkout: Path,
    cc_tito_checkout: Path,
    output_dir: Path,
) -> tuple[Path, str, str]:
    """Package two clean local checkouts and derive all provenance automatically."""
    dots_checkout, dots_revision = _validated_checkout(dots_checkout, "dots-litellm")
    cc_tito_checkout, cc_tito_revision = _validated_checkout(
        cc_tito_checkout, "cc-tito"
    )
    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / (
        f"cua-gateway-{dots_revision[:12]}-{cc_tito_revision[:12]}.tar.gz"
    )
    if archive.is_file():
        try:
            existing_revisions = _validate_archive(archive)
        except ValueError:
            existing_revisions = None
        if existing_revisions == (dots_revision, cc_tito_revision):
            return archive, dots_revision, cc_tito_revision

    with tempfile.TemporaryDirectory(dir=output_dir) as temporary_dir:
        temporary_root = Path(temporary_dir)
        dots_tar = temporary_root / "dots.tar"
        cc_tito_tar = temporary_root / "cc-tito.tar"
        staged_archive = temporary_root / archive.name
        _git(
            dots_checkout,
            "archive",
            "--format=tar",
            f"--output={dots_tar}",
            dots_revision,
            "litellm",
        )
        _git(
            cc_tito_checkout,
            "archive",
            "--format=tar",
            f"--prefix={CC_TITO_ROOT}/",
            f"--output={cc_tito_tar}",
            cc_tito_revision,
        )
        with tarfile.open(staged_archive, "w:gz") as destination:
            _copy_tar_members(dots_tar, destination)
            _copy_tar_members(cc_tito_tar, destination)
            _add_text_member(destination, DOTS_REVISION_FILE, dots_revision)
            _add_text_member(
                destination,
                CC_TITO_REVISION_FILE,
                cc_tito_revision,
            )
        _validate_archive(staged_archive)
        # Readers must see either the previous complete bundle or the new
        # complete bundle. Writing directly to the shared cache path can make
        # concurrent Trial.create() calls observe a truncated gzip stream.
        staged_archive.replace(archive)
    _validate_archive(archive)
    return archive, dots_revision, cc_tito_revision


def _validated_checkout(checkout: Path, name: str) -> tuple[Path, str]:
    checkout = checkout.expanduser().resolve()
    if not (checkout / ".git").exists():
        raise ValueError(f"not a git checkout: {checkout}")
    dirty = _git(checkout, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise ValueError(
            f"{name} checkout has uncommitted changes, so HEAD would not describe "
            f"the bundle; commit or stash first:\n{dirty}"
        )
    revision = _git(checkout, "rev-parse", "HEAD")
    if not _FULL_COMMIT.fullmatch(revision):
        raise ValueError(f"unexpected git rev-parse output: {revision!r}")
    return checkout, revision


def _copy_tar_members(source_path: Path, destination: tarfile.TarFile) -> None:
    with tarfile.open(source_path, "r:") as source:
        for member in source:
            payload = source.extractfile(member) if member.isfile() else None
            destination.addfile(member, payload)


def _add_text_member(
    destination: tarfile.TarFile,
    name: str,
    value: str,
) -> None:
    payload = f"{value}\n".encode()
    member = tarfile.TarInfo(name)
    member.mode = 0o444
    member.mtime = 0
    member.size = len(payload)
    destination.addfile(member, io.BytesIO(payload))


def _git(checkout: Path, *args: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(checkout), *args),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(
            f"git {' '.join(args)} failed in {checkout}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _validate_archive(path: Path) -> tuple[str, str]:
    if not path.is_file():
        raise ValueError(f"dynamic gateway source archive not found: {path}")
    try:
        with tarfile.open(path, "r:gz") as archive:
            names: set[str] = set()
            revisions: dict[str, str] = {}
            for member in archive.getmembers():
                pure = PurePosixPath(member.name)
                if pure.is_absolute() or ".." in pure.parts:
                    raise ValueError(
                        f"unsafe path in gateway source archive: {member.name}"
                    )
                if member.issym():
                    _validate_relative_symlink(member.name, member.linkname)
                elif not (member.isfile() or member.isdir()):
                    raise ValueError(
                        "gateway source archive may contain only files, directories, "
                        f"and internal relative symlinks: {member.name}"
                    )
                if member.isfile():
                    name = member.name.removeprefix("./")
                    names.add(name)
                    if name in {DOTS_REVISION_FILE, CC_TITO_REVISION_FILE}:
                        stream = archive.extractfile(member)
                        if stream is None or member.size > 128:
                            raise ValueError(f"invalid gateway revision file: {name}")
                        revisions[name] = stream.read().decode("ascii").strip()
    except (tarfile.TarError, OSError, EOFError) as error:
        raise ValueError(f"invalid gateway source tar.gz: {path}") from error
    missing = set(_BUNDLE_REQUIRED_FILES) - names
    if missing:
        raise ValueError(
            "gateway source archive is missing: " + ", ".join(sorted(missing))
        )
    for name in (DOTS_REVISION_FILE, CC_TITO_REVISION_FILE):
        if not _FULL_COMMIT.fullmatch(revisions.get(name, "")):
            raise ValueError(f"invalid gateway revision file: {name}")
    return revisions[DOTS_REVISION_FILE], revisions[CC_TITO_REVISION_FILE]


def _archive_launcher_manages_image_loader(path: Path) -> bool:
    """Return whether the pinned launcher already invokes ImageVolume's loader."""
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if member.name.removeprefix("./") != LAUNCHER or not member.isfile():
                continue
            if member.size > 1024 * 1024:
                raise ValueError("gateway launcher unexpectedly exceeds 1 MiB")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("gateway launcher is unreadable")
            launcher = stream.read().decode("utf-8")
            return '"${LOADER}" --library-path' in launcher
    raise ValueError(f"gateway source archive is missing: {LAUNCHER}")


def _validate_git_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "model_gateway_git_url must be a credential-free HTTPS repository URL"
        )


def _validate_relative_symlink(name: str, target: str) -> None:
    target_path = PurePosixPath(target)
    if target_path.is_absolute():
        raise ValueError(
            f"unsafe symlink in gateway source archive: {name} -> {target}"
        )
    parts: list[str] = []
    for part in (*PurePosixPath(name).parent.parts, *target_path.parts):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                raise ValueError(
                    f"unsafe symlink in gateway source archive: {name} -> {target}"
                )
            parts.pop()
        else:
            parts.append(part)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _exec_checked(
    sandbox: _Sandbox,
    command: str,
    *,
    operation: str,
    timeout_sec: int,
    suppress_stdout: bool = True,
    env: dict[str, str] | None = None,
) -> None:
    result = await sandbox.exec(
        command,
        user="root",
        timeout_sec=timeout_sec,
        suppress_stdout=suppress_stdout,
        env=env,
    )
    if result.return_code != 0:
        detail = (result.stderr or result.stdout or "unknown failure").strip()
        raise RuntimeError(f"Failed to {operation}: {detail}")


def render_timeout_override(original: bytes, timeout_sec: int) -> bytes:
    """Keep model routing and other settings intact while overriding both timeouts."""
    if (
        isinstance(timeout_sec, bool)
        or not isinstance(timeout_sec, int)
        or timeout_sec <= 0
    ):
        raise ValueError("Gateway timeout must be a positive integer")
    config = yaml.safe_load(original)
    if not isinstance(config, dict) or not isinstance(config.get("model_list"), list):
        raise TypeError("Gateway configuration must have a model_list")
    if not config["model_list"]:
        raise ValueError("Gateway model_list must not be empty")
    for model in config["model_list"]:
        if not isinstance(model, dict) or not isinstance(
            model.get("litellm_params"), dict
        ):
            raise TypeError("Every gateway model must have litellm_params")
        model["litellm_params"].update(timeout=timeout_sec, stream_timeout=timeout_sec)
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")
