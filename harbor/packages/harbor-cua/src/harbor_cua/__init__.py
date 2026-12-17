"""Shared computer-use runtime; provider dependencies load only when selected."""

from importlib import import_module

_EXPORTS = {
    "CuaClaudeCode": ("claude_code", "CuaClaudeCode"),
    "CuaClaudeSDK": ("claude_sdk", "CuaClaudeSDK"),
    "CuaCodex": ("codex", "CuaCodex"),
    "ClaudeHarnessProfile": ("harness_profile", "ClaudeHarnessProfile"),
    "CodexHarnessProfile": ("codex_profile", "CodexHarnessProfile"),
    "CuaRuntimeProfile": ("runtime_profile", "CuaRuntimeProfile"),
    "BenchmarkDriver": ("driver", "BenchmarkDriver"),
    "BenchmarkScore": ("driver", "BenchmarkScore"),
    "DriverContext": ("driver", "DriverContext"),
}
__all__ = list(_EXPORTS)


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    module, attribute = _EXPORTS[name]
    value = getattr(import_module("harbor_cua." + module), attribute)
    globals()[name] = value
    return value
