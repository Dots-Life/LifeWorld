"""Profile-driven Codex harness for computer-use benchmarks."""

from __future__ import annotations

import json
import math
import re
import shlex
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, ClassVar, Literal, cast

from harbor.agents.installed.base import with_prompt_template
from harbor.agents.installed.codex import Codex
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trial.paths import EnvironmentPaths
from harbor_cua.codex_profile import (
    CodexHarnessProfile,
    load_codex_harness_profile,
)

_CODEX_HOME = EnvironmentPaths.agent_dir.as_posix()
_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_PROVIDER_RESERVED_KEYS = {
    "name",
    "base_url",
    "env_key",
    "experimental_bearer_token",
}


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_key(value: str) -> str:
    return value if _BARE_TOML_KEY.fullmatch(value) else _toml_str(value)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Codex provider overrides must use finite floats")
        return repr(value)
    if isinstance(value, str):
        return _toml_str(value)
    raise TypeError(
        "Codex provider overrides must be scalar strings, booleans, or numbers"
    )


class CuaCodex(Codex):
    """Codex whose computer-use policy is supplied by a pinned profile."""

    DEFAULT_HARNESS_PROFILE_IMPORT_PATH: ClassVar[str | None] = None

    def __init__(
        self,
        logs_dir: Path,
        *,
        harness_profile_import_path: str | None = None,
        harness_profile_revision: str | None = None,
        version: str | None = None,
        base_url: str | None = None,
        cua_server_url: str | None = None,
        model_catalog_path: str | None = None,
        web_search: Literal["disabled", "cached", "indexed", "live"] | None = None,
        feature_overrides: Mapping[str, bool] | None = None,
        provider_overrides: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        import_path = (
            harness_profile_import_path or self.DEFAULT_HARNESS_PROFILE_IMPORT_PATH
        )
        if not import_path:
            raise ValueError("harness_profile_import_path is required")
        profile = load_codex_harness_profile(import_path)
        actual_revision = profile.revision()
        if (
            harness_profile_revision is not None
            and harness_profile_revision != actual_revision
        ):
            raise ValueError(
                "harness_profile_revision does not match the selected profile"
            )
        self._requested_harness_profile_revision = harness_profile_revision

        requested_version = version or profile.cli_version
        if requested_version != profile.cli_version:
            raise ValueError(
                "Codex version is fixed by the harness profile: "
                f"{requested_version} != {profile.cli_version}"
            )
        super().__init__(logs_dir=logs_dir, version=requested_version, **kwargs)

        normalized_base_url = (base_url or profile.default_base_url).strip().rstrip("/")
        if not normalized_base_url:
            raise ValueError("CUA Codex base_url cannot be empty")

        if web_search not in {None, "disabled", "cached", "indexed", "live"}:
            raise ValueError(
                "CUA Codex web_search must be disabled, cached, indexed, or live"
            )

        features = {**profile.feature_defaults, **dict(feature_overrides or {})}
        if any(
            not isinstance(key, str) or not isinstance(value, bool)
            for key, value in features.items()
        ):
            raise TypeError("Codex feature_overrides must map string keys to booleans")

        provider = {**profile.provider_defaults, **dict(provider_overrides or {})}
        reserved = _PROVIDER_RESERVED_KEYS.intersection(provider)
        if reserved:
            raise ValueError(
                "Codex provider_overrides cannot replace pinned keys: "
                f"{sorted(reserved)}"
            )
        for key, value in provider.items():
            if not isinstance(key, str):
                raise TypeError("Codex provider override keys must be strings")
            _toml_value(value)

        self.harness_profile: CodexHarnessProfile = profile
        self._harness_profile_import_path = import_path
        self._harness_profile_revision = actual_revision
        self._base_url = normalized_base_url
        self._cua_server_url = cua_server_url
        self._web_search = web_search
        self._model_catalog_path = (
            Path(model_catalog_path) if model_catalog_path is not None else None
        )
        self._feature_overrides = features
        self._provider_overrides = provider
        self._profile_runtime_ready = False
        self.harness_profile.validate_mcp_servers(self.mcp_servers)

    async def _preinstalled_codex_ok(self, environment: BaseEnvironment) -> bool:
        try:
            result = await cast(Any, environment).exec(
                "command -v codex >/dev/null 2>&1 && codex --version",
                timeout_sec=30,
                suppress_stdout=False,
            )
        except Exception:  # noqa: BLE001 - an unavailable probe means not installed
            return False
        if result.return_code != 0 or not result.stdout:
            return False
        installed = self.parse_version(result.stdout)
        if installed != self._version:
            self.logger.debug(
                "CUA Codex preinstalled version %s does not match %s",
                installed,
                self._version,
            )
            return False
        return True

    async def install(self, environment: BaseEnvironment) -> None:
        if await self._preinstalled_codex_ok(environment):
            return
        if self.harness_profile.require_preinstalled:
            raise RuntimeError(
                "codex is not baked into this CUA image at the profile-pinned "
                f"version {self._version!r}; install the required fork in the image"
            )
        await super().install(environment)

    async def setup(self, environment: BaseEnvironment) -> None:
        await super().setup(environment)
        await self.harness_profile.setup_hook(environment)
        self._profile_runtime_ready = True
        self._write_profile_artifact_manifests()

    def _build_config_toml(
        self,
        cua_server_url: str,
        *,
        catalog_path: str | None = None,
        map_command: Callable[[str], str] | None = None,
        map_arg: Callable[[str], str] | None = None,
    ) -> str:
        map_command = map_command or (lambda value: value)
        map_arg = map_arg or (lambda value: value)
        provider_name = self.harness_profile.provider_name
        lines: list[str] = []
        if self._model_catalog_path is not None:
            lines.append(
                "model_catalog_json = "
                + _toml_str(catalog_path or f"{_CODEX_HOME}/model_catalog.json")
            )
        if self._web_search is not None:
            lines.append(f"web_search = {_toml_str(self._web_search)}")
        lines.append(f"model_provider = {_toml_str(provider_name)}")

        for server in self.mcp_servers:
            lines.extend(("", f"[mcp_servers.{_toml_key(server.name)}]"))
            if server.transport == "stdio":
                lines.append('type = "stdio"')
                lines.append(
                    f"command = {_toml_str(map_command(server.command or ''))}"
                )
                args = ", ".join(_toml_str(map_arg(arg)) for arg in server.args)
                lines.append(f"args = [{args}]")
                if server.name in self.harness_profile.cua_mcp_server_names:
                    lines.append(
                        f"env = {{ CUA_SERVER_URL = {_toml_str(cua_server_url)} }}"
                    )
            else:
                lines.append(f"url = {_toml_str(server.url or '')}")

        lines.extend(
            (
                "",
                f"[model_providers.{_toml_key(provider_name)}]",
                f"name = {_toml_str(provider_name)}",
                f"base_url = {_toml_str(self._base_url)}",
                f"env_key = {_toml_str(self.harness_profile.provider_env_key)}",
            )
        )
        for key, value in sorted(self._provider_overrides.items()):
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")

        if self._feature_overrides:
            lines.extend(("", "[features]"))
            for key, value in sorted(self._feature_overrides.items()):
                lines.append(f"{_toml_key(key)} = {_toml_value(value)}")

        return "\n".join(lines) + "\n"

    def _build_exec_command(self, prompt_path: str) -> str:
        if not self.model_name:
            raise ValueError("Model name is required")
        quoted_prompt = shlex.quote(prompt_path)
        cli_flags = self.build_cli_flags()
        extra_flags = f"{cli_flags} " if cli_flags else ""
        output_path = shlex.quote(
            str(EnvironmentPaths.agent_dir / self._OUTPUT_FILENAME)
        )
        stderr_path = shlex.quote(str(EnvironmentPaths.agent_dir / "codex-stderr.log"))
        return (
            f"exec 3< {quoted_prompt}; rm -f {quoted_prompt}; "
            "codex exec "
            "--dangerously-bypass-approvals-and-sandbox "
            "--skip-git-repo-check "
            f"--model {shlex.quote((getattr(self, "_visible_model", None) or self.model_name))} "
            "--json "
            f"{extra_flags}"
            "<&3 3<&- "
            f"> {output_path} 2> {stderr_path}"
        )

    def _write_harness_manifest(self) -> None:
        payload = {
            **dict(self.harness_profile.manifest_metadata),
            "schema_version": 1,
            "profile_id": self.harness_profile.profile_id,
            "profile_revision": self._harness_profile_revision,
            "requested_profile_revision": self._requested_harness_profile_revision,
            "codex_cli_version": self._version,
            "mcp_servers": [
                server.model_dump(mode="json") for server in self.mcp_servers
            ],
            "model_provider": self.harness_profile.provider_name,
            "provider_base_url": self._base_url,
            "provider_env_key": self.harness_profile.provider_env_key,
            "provider_overrides": dict(self._provider_overrides),
            "feature_overrides": dict(self._feature_overrides),
            "web_search": self._web_search,
            "reasoning_effort": self._resolved_flags.get("reasoning_effort"),
        }
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "harness.json").write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _write_profile_artifact_manifests(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        for name, payload in self.harness_profile.artifact_manifests.items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or path.name != str(path):
                raise ValueError(f"Invalid harness artifact manifest name: {name!r}")
            (self.logs_dir / path).write_text(
                json.dumps(dict(payload), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        del context
        if not self._profile_runtime_ready:
            await self.harness_profile.setup_hook(environment)
            self._profile_runtime_ready = True
            self._write_profile_artifact_manifests()
        self._write_harness_manifest()

        env = {
            "CODEX_HOME": _CODEX_HOME,
            "NO_COLOR": "1",
            self.harness_profile.provider_env_key: (
                self._get_env(self.harness_profile.provider_env_key) or "empty"
            ),
        }
        cua_port = int(getattr(environment, "_cua_port", 5000) or 5000)
        cua_server_url = self._cua_server_url or f"http://localhost:{cua_port}"
        config_toml = self._build_config_toml(cua_server_url)
        setup_command = (
            'mkdir -p "$CODEX_HOME" && '
            f'printf %s {shlex.quote(config_toml)} > "$CODEX_HOME/config.toml"'
        )
        skills_command = self._build_register_skills_command()
        if skills_command:
            setup_command += f" && {skills_command}"
        await self.exec_as_agent(environment, command=setup_command, env=env)

        if self._model_catalog_path is not None:
            await environment.upload_file(
                self._model_catalog_path,
                f"{_CODEX_HOME}/model_catalog.json",
            )

        target_prompt = f"{_CODEX_HOME}/.harbor-prompt"
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".harbor-prompt",
            delete=False,
            encoding="utf-8",
        ) as prompt_file:
            prompt_file.write(instruction)
            host_prompt = Path(prompt_file.name)
        try:
            await environment.upload_file(host_prompt, target_prompt)
        finally:
            host_prompt.unlink(missing_ok=True)

        await self.exec_as_agent(
            environment,
            command=self._build_exec_command(target_prompt),
            env=env,
        )


__all__ = ["CuaCodex"]
