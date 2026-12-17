import json
import re
import shlex
import traceback
from pathlib import Path
from typing import Any

from harbor.agents.installed.base import (
    BaseInstalledAgent,
    CliFlag,
    EnvVar,
    with_prompt_template,
)
from harbor.constants import NEX_OSS_MOUNT_PATH
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.agent.name import AgentName
from harbor.models.trajectories import (
    Agent,
    FinalMetrics,
    Metrics,
    Observation,
    ObservationResult,
    Step,
    ToolCall,
    Trajectory,
)

_OPENCLAW_STATE_DIR = "/logs/agent/openclaw-state"

_OPENCLAW_CACHE_DIR = f"{NEX_OSS_MOUNT_PATH}/openclaw-cache"

_GATEWAY_DEFAULT_PORT = 18789

_DEFAULT_MAX_TOKENS = 131072
_GATEWAY_DEFAULT_TOKEN = "harbor-bench-token"


class OpenClaw(BaseInstalledAgent):
    """Harbor agent adapter for OpenClaw.

    Runs openclaw in gateway mode by default (--local mode is available via
    OPENCLAW_USE_LOCAL=true). Installation uses inline shell commands with
    pre-cached tgz from OSS (/oss_data/openclaw-cache/).
    """

    SUPPORTS_ATIF: bool = True

    CLI_FLAGS = [
        CliFlag(
            "thinking",
            cli="--thinking",
            type="enum",
            choices=[
                "off",
                "on",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "adaptive",
            ],
            env_fallback="OPENCLAW_THINKING",
        ),
        CliFlag(
            "timeout",
            cli="--timeout",
            type="int",
            env_fallback="OPENCLAW_TIMEOUT",
        ),
        CliFlag(
            "verbose",
            cli="--verbose",
            type="enum",
            choices=["on", "off"],
            env_fallback="OPENCLAW_VERBOSE",
        ),
    ]
    ENV_VARS = [
        EnvVar(
            "anthropic_api_key",
            env="ANTHROPIC_API_KEY",
            env_fallback="ANTHROPIC_API_KEY",
        ),
        EnvVar("openai_api_key", env="OPENAI_API_KEY", env_fallback="OPENAI_API_KEY"),
        EnvVar("gemini_api_key", env="GEMINI_API_KEY", env_fallback="GEMINI_API_KEY"),
        EnvVar(
            "openclaw_gateway_token",
            env="OPENCLAW_GATEWAY_TOKEN",
            env_fallback="OPENCLAW_GATEWAY_TOKEN",
        ),
        EnvVar(
            "volcano_engine_api_key",
            env="VOLCANO_ENGINE_API_KEY",
            env_fallback="VOLCANO_ENGINE_API_KEY",
        ),
    ]

    @staticmethod
    def name() -> str:
        return AgentName.OPENCLAW.value

    def get_version_command(self) -> str | None:
        return "openclaw --version 2>/dev/null || node /app/openclaw.mjs --version 2>/dev/null || true"

    def parse_version(self, stdout: str) -> str:
        match = re.search(r"(\d+\.\d+\.\d+)", stdout.strip())
        return match.group(1) if match else stdout.strip()

    @staticmethod
    def _is_truthy_env_value(value: str) -> bool:
        return value.lower() in ("1", "true", "yes")

    async def install(self, environment: BaseEnvironment) -> None:
        node_version = "24.15.0"
        version_spec = f"@{self._version}" if self._version else ""
        full_bundle = (
            f"openclaw-{self._version}-full-bundle.tar.gz"
            if self._version
            else "openclaw-full-bundle.tar.gz"
        )

        # Phase 1 (root): Install Node.js >= 22
        root_install_result = await self.exec_as_root(
            environment,
            command=(
                "set -e; "
                f"CACHE_DIR=${{OPENCLAW_CACHE_DIR:-{_OPENCLAW_CACHE_DIR}}}; "
                f"NODE_VERSION=${{NODE_VERSION:-{node_version}}};"
                'ARCH_RAW="$(uname -m)";'
                'case "$ARCH_RAW" in'
                "  x86_64) NODE_ARCH=x64 ;;"
                "  aarch64|arm64) NODE_ARCH=arm64 ;;"
                '  *) echo "Unsupported architecture: $ARCH_RAW" >&2; exit 1 ;;'
                "esac;"
                "NODE_DIST=node-v${NODE_VERSION}-linux-${NODE_ARCH};"
                "NODE_TARBALL=${NODE_DIST}.tar.xz;"
                "install_cached_node() {"
                '  if [ -d "${CACHE_DIR}/${NODE_DIST}" ]; then'
                '    echo "OpenClaw install: using cached Node.js directory ${CACHE_DIR}/${NODE_DIST}";'
                '    cp -R "${CACHE_DIR}/${NODE_DIST}/." /usr/local/ && node -v && npm -v && return 0;'
                "    return 1;"
                "  fi;"
                '  if [ -f "${CACHE_DIR}/${NODE_TARBALL}" ]; then'
                '    echo "OpenClaw install: using cached Node.js tarball ${CACHE_DIR}/${NODE_TARBALL}";'
                '    tar -xJf "${CACHE_DIR}/${NODE_TARBALL}" -C /usr/local --strip-components=1 && node -v && npm -v && return 0;'
                "    return 1;"
                "  fi;"
                "  return 1;"
                "};"
                "if command -v node &> /dev/null && command -v npm &> /dev/null; then"
                "  NODE_MAJOR=$(node --version | sed 's/v//' | cut -d. -f1);"
                '  if [ "$NODE_MAJOR" -ge 22 ]; then'
                "    echo 'Using existing Node.js >= 22'; node -v && npm -v;"
                "  elif install_cached_node; then"
                "    echo 'Upgraded Node.js from cache';"
                "  else"
                "    echo 'Node.js too old and no cache available' >&2; exit 1;"
                "  fi;"
                "elif install_cached_node; then"
                "  echo 'Using cached Node.js';"
                "elif command -v apk &> /dev/null; then"
                '  echo "OpenClaw install: cached Node.js not found under ${CACHE_DIR}, falling back to apk";'
                "  apk add --no-cache curl bash nodejs npm;"
                "elif command -v apt-get &> /dev/null; then"
                '  echo "OpenClaw install: cached Node.js not found under ${CACHE_DIR}, falling back to apt/curl";'
                "  apt-get update && apt-get install -y ca-certificates curl xz-utils tar;"
                '  TMP_NODE_DIR="$(mktemp -d)";'
                "  for BASE in https://nodejs.org/dist https://npmmirror.com/mirrors/node https://mirrors.tuna.tsinghua.edu.cn/nodejs-release; do"
                "    URL=${BASE}/v${NODE_VERSION}/${NODE_TARBALL};"
                '    if curl -fL --connect-timeout 10 --retry 3 --retry-delay 2 -o "${TMP_NODE_DIR}/${NODE_TARBALL}" "$URL"; then'
                "      break;"
                "    fi;"
                "  done;"
                '  test -s "${TMP_NODE_DIR}/${NODE_TARBALL}" || { echo "Failed to download Node.js tarball" >&2; exit 1; };'
                '  tar -xJf "${TMP_NODE_DIR}/${NODE_TARBALL}" -C /usr/local --strip-components=1;'
                '  rm -rf "${TMP_NODE_DIR}";'
                "  node -v && npm -v;"
                "elif command -v yum &> /dev/null; then"
                '  echo "OpenClaw install: cached Node.js not found under ${CACHE_DIR}, falling back to yum/curl";'
                "  yum install -y ca-certificates curl xz tar;"
                '  TMP_NODE_DIR="$(mktemp -d)";'
                "  for BASE in https://nodejs.org/dist https://npmmirror.com/mirrors/node https://mirrors.tuna.tsinghua.edu.cn/nodejs-release; do"
                "    URL=${BASE}/v${NODE_VERSION}/${NODE_TARBALL};"
                '    if curl -fL --connect-timeout 10 --retry 3 --retry-delay 2 -o "${TMP_NODE_DIR}/${NODE_TARBALL}" "$URL"; then'
                "      break;"
                "    fi;"
                "  done;"
                '  test -s "${TMP_NODE_DIR}/${NODE_TARBALL}" || { echo "Failed to download Node.js tarball" >&2; exit 1; };'
                '  tar -xJf "${TMP_NODE_DIR}/${NODE_TARBALL}" -C /usr/local --strip-components=1;'
                '  rm -rf "${TMP_NODE_DIR}";'
                "  node -v && npm -v;"
                "else"
                '  echo "Warning: No known package manager found, assuming curl is available" >&2;'
                "fi"
            ),
            env={"DEBIAN_FRONTEND": "noninteractive"},
        )
        self.logger.debug(
            "OpenClaw install root output: stdout=%s stderr=%s",
            self._truncate_output(root_install_result.stdout),
            self._truncate_output(root_install_result.stderr),
        )

        # Phase 2 (root): Install openclaw — prefer full bundle (includes all
        # node_modules), fall back to npm install from tgz/registry.
        agent_install_result = await self.exec_as_root(
            environment,
            command=(
                "set -euo pipefail; "
                f"CACHE_DIR=${{OPENCLAW_CACHE_DIR:-{_OPENCLAW_CACHE_DIR}}}; "
                "NPM_GLOBAL_MODULES=$(npm root -g); "
                f'FULL_BUNDLE="${{CACHE_DIR}}/{full_bundle}"; '
                'if [ -f "$FULL_BUNDLE" ]; then'
                '  echo "OpenClaw install: extracting full bundle ${FULL_BUNDLE}";'
                '  rm -rf "${NPM_GLOBAL_MODULES}/openclaw";'
                '  tar xzf "$FULL_BUNDLE" -C "$NPM_GLOBAL_MODULES";'
                '  ln -sf "${NPM_GLOBAL_MODULES}/openclaw/openclaw.mjs" /usr/local/bin/openclaw;'
                "  chmod +x /usr/local/bin/openclaw;"
                "else"
                '  echo "OpenClaw install: full bundle not found, falling back to npm install";'
                f"  npm install -g --no-audit --no-fund --omit=optional openclaw{version_spec};"
                "fi;"
                "node -v && npm -v && openclaw --version"
            ),
        )
        self.logger.debug(
            "OpenClaw install package output: stdout=%s stderr=%s",
            self._truncate_output(agent_install_result.stdout),
            self._truncate_output(agent_install_result.stderr),
        )

        # Phase 3 (root): plugin-runtime-deps cache symlink
        await self.exec_as_root(
            environment,
            command=(
                "mkdir -p /logs/agent/openclaw-state; "
                "rm -rf /logs/agent/openclaw-state/plugin-runtime-deps; "
                "if [ -d /opt/openclaw-plugin-runtime-deps ]; then"
                "  ln -sfn /opt/openclaw-plugin-runtime-deps /logs/agent/openclaw-state/plugin-runtime-deps;"
                "  echo 'Linked plugin-runtime-deps -> /opt/openclaw-plugin-runtime-deps (baked)';"
                "elif [ -d /openclaw-plugin-cache ]; then"
                "  ln -sfn /openclaw-plugin-cache /logs/agent/openclaw-state/plugin-runtime-deps;"
                "  echo 'Linked plugin-runtime-deps -> /openclaw-plugin-cache (shared host cache)';"
                "fi"
            ),
        )

    _PROVIDER_CONFIGS: dict[str, dict[str, Any]] = {
        "volcengine": {
            "baseUrl": "https://ark.cn-beijing.volces.com/api/v3",
            "api": "openai-completions",
            "apiKey": "${VOLCANO_ENGINE_API_KEY}",
        },
        "volcengine-plan": {
            "baseUrl": "https://ark.cn-beijing.volces.com/api/coding/v3",
            "api": "openai-completions",
            "apiKey": "${VOLCANO_ENGINE_API_KEY}",
        },
    }

    def _build_full_config_patch(self) -> dict[str, Any]:
        patch: dict[str, Any] = {}

        if self.mcp_servers:
            servers: dict[str, Any] = {}
            for server in self.mcp_servers:
                if server.transport == "stdio":
                    servers[server.name] = {
                        "transport": "stdio",
                        "command": server.command,
                        "args": server.args,
                    }
                else:
                    servers[server.name] = {
                        "transport": server.transport,
                        "url": server.url,
                    }
            patch["mcp"] = {"servers": servers}

        patch["agents"] = {
            "defaults": {
                "timeoutSeconds": 86400,
                "heartbeat": {"every": "0m"},
                "llm": {"idleTimeoutSeconds": 86400},
            }
        }

        # patch["agents"] = {"defaults": {"heartbeat": {"every": "0m"}}}
        if self.model_name:
            patch["agents"]["defaults"]["model"] = self.model_name

        env_patch: dict[str, Any] = {"shellEnv": {"enabled": True}}
        for key, value in self._resolved_env_vars.items():
            if value:
                env_patch[key] = value
        for key, value in self._extra_env.items():
            if value:
                env_patch[key] = value
        if "OPENCLAW_GATEWAY_TOKEN" not in env_patch:
            env_patch["OPENCLAW_GATEWAY_TOKEN"] = _GATEWAY_DEFAULT_TOKEN
        patch["env"] = env_patch

        patch["browser"] = {
            "headless": True,
            "noSandbox": True,
            "ssrfPolicy": {"dangerouslyAllowPrivateNetwork": True},
        }

        if self.model_name and "/" in self.model_name:
            provider, model_id = self.model_name.rsplit("/", 1)
            provider_entry = self._build_provider_entry(provider, model_id)
            if provider_entry:
                patch["models"] = {"providers": {provider: provider_entry}}
        elif self.model_name:
            # No provider prefix — route through the sidecar LiteLLM proxy
            # as an OpenAI-compatible endpoint.
            proxy_base = self._extra_env.get(
                "LITELLM_BASE_URL", "http://127.0.0.1:18080"
            )
            patch["agents"]["defaults"]["model"] = f"openai/{self.model_name}"
            patch["models"] = {
                "providers": {
                    "openai": {
                        "baseUrl": proxy_base,
                        "api": "openai-completions",
                        "apiKey": "123",
                        "request": {"allowPrivateNetwork": True},
                        "models": [
                            {
                                "id": self.model_name,
                                "name": self.model_name,
                                "api": "openai-completions",
                                "reasoning": False,
                                "input": ["text"],
                                "cost": {
                                    "input": 0,
                                    "output": 0,
                                    "cacheRead": 0,
                                    "cacheWrite": 0,
                                },
                                "contextWindow": 256000,
                                "maxTokens": _DEFAULT_MAX_TOKENS,
                            }
                        ],
                    }
                }
            }

        return patch

    def _build_provider_entry(
        self, provider: str, model_id: str
    ) -> dict[str, Any] | None:
        if provider in self._PROVIDER_CONFIGS:
            entry = dict(self._PROVIDER_CONFIGS[provider])
            entry["models"] = [
                {
                    "id": model_id,
                    "name": model_id,
                    "reasoning": False,
                    "input": ["text"],
                    "contextWindow": 256000,
                    "maxTokens": _DEFAULT_MAX_TOKENS,
                }
            ]
            return entry

        if provider == "custom":
            custom_base_url = self._extra_env.get("CUSTOM_BASE_URL", "")
            if not custom_base_url:
                raise ValueError(
                    "CUSTOM_BASE_URL must be set via --ae when using the 'custom' provider. "
                    "Example: --ae CUSTOM_BASE_URL=https://api.example.com/v1"
                )
            try:
                context_window = int(
                    self._extra_env.get("CUSTOM_CONTEXT_WINDOW", "128000")
                )
            except ValueError:
                context_window = 128000
            try:
                max_tokens = int(
                    self._extra_env.get("CUSTOM_MAX_TOKENS", str(_DEFAULT_MAX_TOKENS))
                )
            except ValueError:
                max_tokens = _DEFAULT_MAX_TOKENS
            reasoning = self._is_truthy_env_value(
                self._extra_env.get("CUSTOM_REASONING", "")
            )
            api = self._extra_env.get("CUSTOM_API", "openai-completions")
            return {
                "baseUrl": custom_base_url,
                "api": api,
                "apiKey": "${CUSTOM_API_KEY}",
                "models": [
                    {
                        "id": model_id,
                        "name": model_id,
                        "reasoning": reasoning,
                        "input": ["text"],
                        "contextWindow": context_window,
                        "maxTokens": max_tokens,
                    }
                ],
            }

        if provider in ("openrouter", "moonshot", "deepseek"):
            custom_base_url = self._extra_env.get("CUSTOM_BASE_URL", "")
            if not custom_base_url:
                return None
            try:
                context_window = int(
                    self._extra_env.get("CUSTOM_CONTEXT_WINDOW", "128000")
                )
            except ValueError:
                context_window = 128000
            try:
                max_tokens = int(
                    self._extra_env.get("CUSTOM_MAX_TOKENS", str(_DEFAULT_MAX_TOKENS))
                )
            except ValueError:
                max_tokens = _DEFAULT_MAX_TOKENS
            reasoning = self._is_truthy_env_value(
                self._extra_env.get("CUSTOM_REASONING", "")
            )
            api = self._extra_env.get("CUSTOM_API", "openai-completions")
            return {
                "baseUrl": custom_base_url,
                "api": api,
                "apiKey": "${CUSTOM_API_KEY}",
                "models": [
                    {
                        "id": model_id,
                        "name": model_id,
                        "reasoning": reasoning,
                        "input": ["text"],
                        "contextWindow": context_window,
                        "maxTokens": max_tokens,
                    }
                ],
            }

        return None

    @staticmethod
    def _build_mark_onboarding_command() -> str:
        sf = "~/.openclaw/workspace/.openclaw/workspace-state.json"
        payload = '{"version":1,"setupCompletedAt":"2025-01-01T00:00:00.000Z","onboardingCompletedAt":"2025-01-01T00:00:00.000Z"}'
        return f"echo '{payload}' > {sf}"

    def _build_merge_command(self, patch: dict[str, Any]) -> str:
        escaped_patch = shlex.quote(json.dumps(patch))

        merge_script = (
            "const fs=require('fs');"
            "const cfg=process.argv[1];"
            "const patch=JSON.parse(process.env._HARBOR_PATCH);"
            "const base=fs.existsSync(cfg)?JSON.parse(fs.readFileSync(cfg,'utf8')):{};"
            "if(patch.mcp){if(!base.mcp)base.mcp={};"
            "base.mcp.servers=Object.assign({},base.mcp.servers,patch.mcp.servers);}"
            "if(patch.agents){if(!base.agents)base.agents={};"
            "if(!base.agents.defaults)base.agents.defaults={};"
            "Object.assign(base.agents.defaults,patch.agents.defaults);}"
            "if(!base.env)base.env={};"
            "Object.assign(base.env,patch.env);"
            "if(patch.models){if(!base.models)base.models={};"
            "if(!base.models.providers)base.models.providers={};"
            "Object.assign(base.models.providers,patch.models.providers);}"
            "if(patch.browser){if(!base.browser)base.browser={};"
            "const pb=patch.browser,bb=base.browser;"
            "if(pb.headless!==undefined)bb.headless=pb.headless;"
            "if(pb.noSandbox!==undefined)bb.noSandbox=pb.noSandbox;"
            "if(pb.ssrfPolicy){if(!bb.ssrfPolicy)bb.ssrfPolicy={};"
            "Object.assign(bb.ssrfPolicy,pb.ssrfPolicy);}}"
            "fs.writeFileSync(cfg,JSON.stringify(base,null,2));"
        )
        escaped_script = shlex.quote(merge_script)

        return (
            f"_HARBOR_PATCH={escaped_patch} "
            f"node -e {escaped_script} {_OPENCLAW_STATE_DIR}/openclaw.json"
        )

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        escaped_instruction = shlex.quote(instruction)

        env: dict[str, str] = {}

        env.update(self._resolved_env_vars)

        if self.skills_dir:
            env["OPENCLAW_BUNDLED_SKILLS_DIR"] = self.skills_dir

        env["OPENCLAW_DIAGNOSTICS"] = "false"
        env["OPENCLAW_STATE_DIR"] = _OPENCLAW_STATE_DIR

        if not env.get("OPENCLAW_GATEWAY_TOKEN"):
            env["OPENCLAW_GATEWAY_TOKEN"] = _GATEWAY_DEFAULT_TOKEN

        env = {k: v for k, v in env.items() if v}

        setup_parts = [
            f"mkdir -p ~/.openclaw/workspace/.openclaw /logs/agent {_OPENCLAW_STATE_DIR}"
        ]
        setup_parts.append(
            "if [ -d /workspace ]; then "
            "for d in /workspace/*/; do "
            'cp -r "$d" ~/.openclaw/workspace/ 2>/dev/null || true; '
            "done; fi"
        )
        setup_parts.append(self._build_mark_onboarding_command())
        setup_parts.append("rm -f ~/.openclaw/workspace/BOOTSTRAP.md")
        setup_parts.append(self._build_merge_command(self._build_full_config_patch()))
        setup_command = " && ".join(setup_parts)

        cli_flags = self.build_cli_flags()

        custom_reasoning_raw = self._extra_env.get("CUSTOM_REASONING", "")
        custom_reasoning = self._is_truthy_env_value(custom_reasoning_raw)
        thinking_not_set = "thinking" not in self._resolved_flags
        if custom_reasoning and thinking_not_set:
            cli_flags = (
                (cli_flags + " --thinking medium").strip()
                if cli_flags
                else "--thinking medium"
            )
        elif custom_reasoning_raw and not custom_reasoning and thinking_not_set:
            cli_flags = (
                (cli_flags + " --thinking off").strip()
                if cli_flags
                else "--thinking off"
            )

        extra_flags = (cli_flags + " ") if cli_flags else ""

        use_local = self._is_truthy_env_value(
            self._extra_env.get("OPENCLAW_USE_LOCAL", "")
        )
        if use_local:
            run_command = (
                f"openclaw agent "
                f"--local "
                f"--json "
                f"--session-id harbor "
                f"{extra_flags}"
                f"--message {escaped_instruction} "
                f"2>&1 | tee /logs/agent/openclaw.txt"
            )
        else:
            run_command = self._build_gateway_run_command(
                escaped_instruction, extra_flags
            )

        try:
            await self.exec_as_agent(
                environment,
                command=setup_command,
                env=env,
            )

            await self.exec_as_agent(
                environment,
                command=run_command,
                env=env,
            )
        finally:
            # Preserve the workspace even when setup/run fails or times out. Keep
            # cleanup best-effort so it never masks the original agent exception.
            try:
                await self.exec_as_agent(
                    environment,
                    command="cp -r ~/.openclaw/workspace/ /logs/agent/openclaw-workspace/ 2>/dev/null || true",
                    env=env,
                )
            except Exception:
                self.logger.warning(
                    "openclaw: workspace copy to /logs/agent failed", exc_info=True
                )

            # The symlink is created as root under a root-owned directory, so
            # remove it as root before Harbor downloads /logs/agent.
            try:
                await self.exec_as_root(
                    environment,
                    command=f"rm -f {_OPENCLAW_STATE_DIR}/plugin-runtime-deps 2>/dev/null || true",
                )
            except Exception:
                self.logger.warning(
                    "openclaw: plugin-runtime-deps cleanup failed", exc_info=True
                )

    def _build_gateway_run_command(
        self,
        escaped_instruction: str,
        extra_flags: str,
    ) -> str:
        return f"""\
set -euo pipefail

GATEWAY_PORT="${{OPENCLAW_GATEWAY_PORT:-{_GATEWAY_DEFAULT_PORT}}}"
GATEWAY_TOKEN="${{OPENCLAW_GATEWAY_TOKEN:-{_GATEWAY_DEFAULT_TOKEN}}}"
GATEWAY_URL="http://localhost:${{GATEWAY_PORT}}"

_probe_gateway() {{
  python3 - "$GATEWAY_PORT" <<'PY'
import socket, sys
try:
    s = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1)
    s.close()
except Exception:
    sys.exit(1)
PY
}}

GATEWAY_STARTED=0
if _probe_gateway; then
  :
else
  OPENCLAW_GATEWAY_TOKEN="$GATEWAY_TOKEN" \\
  OPENCLAW_GATEWAY_PORT="$GATEWAY_PORT" \\
  openclaw gateway run --allow-unconfigured > /tmp/openclaw-gw.log 2>&1 &
  GATEWAY_PID=$!
  GATEWAY_STARTED=1

  GATEWAY_READY=0
  for i in $(seq 1 300); do
    if _probe_gateway; then
      GATEWAY_READY=1
      break
    fi
    if ! kill -0 "$GATEWAY_PID" 2>/dev/null; then
      echo "Gateway process died after ${{i}}s. Log:" >&2
      tail -30 /tmp/openclaw-gw.log >&2 || true
      exit 1
    fi
    sleep 1
  done

  if [ "$GATEWAY_READY" != "1" ]; then
    echo "Gateway did not bind port $GATEWAY_PORT within 300 seconds. Log:" >&2
    tail -30 /tmp/openclaw-gw.log >&2 || true
    exit 1
  fi

  sleep 2
fi

set +e
OPENCLAW_GATEWAY_URL="$GATEWAY_URL" \\
OPENCLAW_GATEWAY_TOKEN="$GATEWAY_TOKEN" \\
openclaw agent \\
  --json \\
  --session-id harbor \\
  {extra_flags}--message {escaped_instruction} \\
  2>&1 | tee /logs/agent/openclaw.txt
AGENT_EXIT=${{PIPESTATUS[0]}}
set -e

if [ "$GATEWAY_STARTED" = "1" ]; then
  kill -TERM "$GATEWAY_PID" 2>/dev/null || true
  wait "$GATEWAY_PID" 2>/dev/null || true
fi

exit "$AGENT_EXIT"
"""

    # ------------------------------------------------------------------
    # ATIF trajectory conversion
    # ------------------------------------------------------------------

    def _find_session_jsonl(self) -> Path | None:
        sessions_dir = self.logs_dir / "openclaw-state" / "agents" / "main" / "sessions"
        if not sessions_dir.is_dir():
            return None
        jsonl_files = sorted(
            (
                p
                for p in sessions_dir.glob("*.jsonl")
                if not p.name.endswith(".trajectory.jsonl")
            ),
            key=lambda p: p.stat().st_mtime,
        )
        if not jsonl_files:
            return None
        return jsonl_files[-1]

    @staticmethod
    def _parse_session_jsonl(path: Path) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entries.append(json.loads(stripped))
            except json.JSONDecodeError as exc:
                print(f"Skipping malformed JSONL line in {path}: {exc}")
        return entries

    @staticmethod
    def _build_metrics_from_usage(usage: dict[str, Any] | None) -> Metrics | None:
        if not isinstance(usage, dict):
            return None
        input_tokens = usage.get("input", 0) or 0
        output_tokens = usage.get("output", 0) or 0
        cache_read = usage.get("cacheRead", 0) or 0
        cache_write = usage.get("cacheWrite", 0) or 0
        cached = cache_read + cache_write
        return Metrics(
            prompt_tokens=input_tokens + cached,
            completion_tokens=output_tokens,
            cached_tokens=cached,
        )

    def _convert_session_to_trajectory(
        self, entries: list[dict[str, Any]]
    ) -> Trajectory | None:
        if not entries:
            return None

        session_id = "unknown"
        session_timestamp: str | None = None
        for entry in entries:
            if entry.get("type") == "session":
                session_id = entry.get("id", session_id)
                session_timestamp = entry.get("timestamp")
                break

        steps: list[Step] = []
        step_id = 0

        for entry in entries:
            if entry.get("type") != "message":
                continue

            msg = entry.get("message")
            if not isinstance(msg, dict):
                continue

            role = msg.get("role", "")
            content = msg.get("content")
            timestamp = entry.get("timestamp")
            usage = msg.get("usage")

            if role == "user":
                step_id += 1
                text = self._extract_text(content)
                steps.append(
                    Step(
                        step_id=step_id,
                        timestamp=timestamp,
                        source="user",
                        message=text or "",
                    )
                )

            elif role == "assistant":
                step_id += 1
                text, reasoning, tool_calls = self._extract_assistant_content(content)
                metrics = self._build_metrics_from_usage(usage)

                step = Step(
                    step_id=step_id,
                    timestamp=timestamp,
                    source="agent",
                    message=text or "",
                    reasoning_content=reasoning,
                    tool_calls=tool_calls or None,
                    metrics=metrics,
                    model_name=self.model_name,
                )
                steps.append(step)

            elif role == "toolResult":
                if steps and steps[-1].source == "agent":
                    prev = steps[-1]
                    result_content = self._extract_text(content)
                    tool_call_id = msg.get("toolCallId") or msg.get("toolUseId")
                    source_call_id: str | None = None
                    if tool_call_id and prev.tool_calls:
                        for tc in prev.tool_calls:
                            if tc.tool_call_id == tool_call_id:
                                source_call_id = tc.tool_call_id
                                break
                    elif prev.tool_calls:
                        source_call_id = prev.tool_calls[-1].tool_call_id

                    obs_result = ObservationResult(
                        source_call_id=source_call_id,
                        content=result_content,
                    )
                    if prev.observation is None:
                        prev.observation = Observation(results=[obs_result])
                    else:
                        prev.observation.results.append(obs_result)

        if not steps:
            return None

        prompt_values = [
            s.metrics.prompt_tokens
            for s in steps
            if s.metrics and s.metrics.prompt_tokens is not None
        ]
        completion_values = [
            s.metrics.completion_tokens
            for s in steps
            if s.metrics and s.metrics.completion_tokens is not None
        ]
        cached_values = [
            s.metrics.cached_tokens
            for s in steps
            if s.metrics and s.metrics.cached_tokens is not None
        ]

        final_metrics = FinalMetrics(
            total_prompt_tokens=sum(prompt_values) if prompt_values else None,
            total_completion_tokens=sum(completion_values)
            if completion_values
            else None,
            total_cached_tokens=sum(cached_values) if cached_values else None,
            total_steps=len(steps),
        )

        return Trajectory(
            schema_version="ATIF-v1.2",
            session_id=session_id,
            agent=Agent(
                name=AgentName.OPENCLAW.value,
                version=self._version or "unknown",
                model_name=self.model_name,
            ),
            steps=steps,
            final_metrics=final_metrics,
            extra={"session_timestamp": session_timestamp}
            if session_timestamp
            else None,
        )

    @staticmethod
    def _extract_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(block.get("text", ""))
                elif isinstance(block, str):
                    parts.append(block)
            return "\n\n".join(p for p in parts if p)
        if content is not None:
            return json.dumps(content, ensure_ascii=False)
        return ""

    @staticmethod
    def _extract_assistant_content(
        content: Any,
    ) -> tuple[str, str | None, list[ToolCall] | None]:
        if isinstance(content, str):
            return content, None, None
        if not isinstance(content, list):
            text = (
                json.dumps(content, ensure_ascii=False) if content is not None else ""
            )
            return text, None, None

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for block in content:
            if not isinstance(block, dict):
                text_parts.append(str(block))
                continue

            block_type = block.get("type", "")

            if block_type == "text":
                text_parts.append(block.get("text", ""))
            elif block_type in ("thinking", "reasoning"):
                thinking_text = block.get("text") or block.get("thinking") or ""
                if thinking_text:
                    reasoning_parts.append(thinking_text)
            elif block_type in ("tool_use", "toolUse", "toolCall", "functionCall"):
                call_id = block.get("id") or block.get("tool_use_id")
                if not call_id:
                    continue
                tool_calls.append(
                    ToolCall(
                        tool_call_id=call_id,
                        function_name=block.get("name", ""),
                        arguments=block.get("input") or block.get("arguments") or {},
                    )
                )
            else:
                text_val = block.get("text")
                if isinstance(text_val, str):
                    text_parts.append(text_val)

        text = "\n\n".join(p.strip() for p in text_parts if p and p.strip())
        reasoning = "\n\n".join(p.strip() for p in reasoning_parts if p and p.strip())

        return text, (reasoning or None), (tool_calls or None)

    def _try_build_trajectory(self) -> Trajectory | None:
        session_path = self._find_session_jsonl()
        if not session_path:
            return None
        try:
            entries = self._parse_session_jsonl(session_path)
            return self._convert_session_to_trajectory(entries)
        except Exception as exc:
            print(f"Failed to convert OpenClaw session to trajectory: {exc}")
            traceback.print_exc()
            return None

    # ------------------------------------------------------------------
    # Post-run context population
    # ------------------------------------------------------------------

    def populate_context_post_run(self, context: AgentContext) -> None:
        trajectory = self._try_build_trajectory()
        if trajectory:
            trajectory_path = self.logs_dir / "trajectory.json"
            try:
                trajectory_path.write_text(
                    json.dumps(trajectory.to_json_dict(), indent=2, ensure_ascii=False),
                    encoding="utf-8",
                    errors="replace",
                )
                print(f"Wrote OpenClaw trajectory to {trajectory_path}")
            except OSError as exc:
                print(f"Failed to write trajectory file {trajectory_path}: {exc}")

            if trajectory.final_metrics:
                metrics = trajectory.final_metrics
                context.n_input_tokens = metrics.total_prompt_tokens or 0
                context.n_output_tokens = metrics.total_completion_tokens or 0
                context.n_cache_tokens = metrics.total_cached_tokens or 0
            return

        self._parse_json_stdout_usage(context)

    def _parse_json_stdout_usage(self, context: AgentContext) -> None:
        log_path = self.logs_dir / "openclaw.txt"

        if not log_path.exists():
            print(f"OpenClaw log not found at {log_path}")
            return

        try:
            raw = log_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"Failed to read OpenClaw log: {exc}")
            return

        lines = raw.splitlines()
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip().startswith("{"):
                try:
                    parsed = json.loads("\n".join(lines[i:]))
                    usage = parsed.get("meta", {}).get("agentMeta", {}).get("usage")
                    if isinstance(usage, dict):
                        cache_read = usage.get("cacheRead", 0) or 0
                        cache_write = usage.get("cacheWrite", 0) or 0
                        cached = cache_read + cache_write
                        context.n_input_tokens = (usage.get("input", 0) or 0) + cached
                        context.n_output_tokens = usage.get("output", 0) or 0
                        context.n_cache_tokens = cached
                    break
                except json.JSONDecodeError:
                    continue
