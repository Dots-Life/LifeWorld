"""LifeWorld bindings of persistent, native CUA client profiles."""

from harbor_cua.codex_server import CuaCodexAppServer
from harbor_cua.opencode import CuaOpenCode
from harbor_cua.openhands import CuaOpenHands

from .configuration import opencode_config
from .native_profile import NativeWorldProfile


class LifeWorldCodex(NativeWorldProfile, CuaCodexAppServer):
    HARNESS = "codex"
    DEFAULT_HARNESS_PROFILE_IMPORT_PATH = (
        "harbor.agents.lifeworld.native_profile:CODEX_PROFILE"
    )

    def __init__(self, *args, web_search="disabled", **kwargs):
        if web_search != "disabled":
            raise ValueError("LifeWorld's model route does not provide web search")
        super().__init__(*args, web_search="disabled", **kwargs)


class LifeWorldOpenCode(NativeWorldProfile, CuaOpenCode):
    HARNESS = "opencode"

    async def setup(self, environment):
        await super().setup(environment)
        if self._native_transport is None:
            raise RuntimeError("native OpenCode transport was not prepared")
        # Pinned OpenCode v1 also applies a 32k request cap independently of
        # provider.limit.output. Keep both controls at the bound model budget.
        native_env = self._native_transport.config["env"]
        if not isinstance(native_env, dict):
            raise RuntimeError("native OpenCode environment was not prepared")
        native_env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] = str(
            self.native_token_limits()["max_output_tokens"]
        )

    def _native_config(self):
        service = self.model_service_config()
        if service is None or not self.model_name:
            raise ValueError("OpenCode model service is not configured")
        return opencode_config(
            self._client_model(),
            service["base_url"],
            [server.model_dump() for server in self.mcp_servers],
            token_limits=self.native_token_limits(),
            compaction_plugin=self.compaction_plugin_path(),
        )


class LifeWorldOpenHands(NativeWorldProfile, CuaOpenHands):
    HARNESS = "openhands-sdk"
    NATIVE_QUESTION = True

    def __init__(self, *args, **kwargs):
        # The SDK's stock 500-iteration ceiling is too small for a multi-party,
        # cross-day personal task. Keep the explicit profile value when the
        # caller provides one; otherwise use the same bounded budget published
        # by launch_profiles for LifeWorld.
        kwargs.setdefault("max_iterations", 2000)
        super().__init__(*args, **kwargs)
