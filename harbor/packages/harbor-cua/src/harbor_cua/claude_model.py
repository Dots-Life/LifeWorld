"""Resolved model settings for both native Claude execution surfaces.

No role, tool permission, transport, or World lifecycle policy belongs here.
Thinking is a declaration of the registered model route: None deliberately
leaves the provider's default intact rather than claiming it was disabled.
"""

from copy import deepcopy
from dataclasses import dataclass, replace

from .model_budget import native_token_budget


@dataclass(frozen=True)
class ClaudeModelSettings:
    context_window: int
    max_output_tokens: int
    supports_vision: bool
    thinking: dict | None

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) != {
            "context_window",
            "max_output_tokens",
            "supports_vision",
            "thinking",
        }:
            raise ValueError("Claude requires resolved native model settings")
        native_token_budget(value["context_window"], value["max_output_tokens"])
        if type(value["supports_vision"]) is not bool:
            raise ValueError("Claude vision capability must be explicit")
        thinking = value["thinking"]
        if thinking is not None:
            if not isinstance(thinking, dict):
                raise ValueError("invalid native thinking settings")
            kind = thinking.get("type")
            if kind in {"disabled", "adaptive"}:
                valid = set(thinking) == {"type"}
            elif kind == "enabled":
                valid = (
                    set(thinking) == {"type", "budget_tokens"}
                    and type(thinking["budget_tokens"]) is int
                    and 0 < thinking["budget_tokens"] < value["max_output_tokens"]
                )
            else:
                valid = False
            if not valid:
                raise ValueError("invalid native thinking settings")
        return cls(**{**value, "thinking": deepcopy(thinking)})

    def environment(self):
        budget = native_token_budget(self.context_window, self.max_output_tokens)
        return {
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(self.max_output_tokens),
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(self.context_window),
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(budget["input_budget"]),
        }

    def apply(self, options):
        # A role cannot silently replace the route's declared token limits with
        # a smaller inherited environment value (the old Actor 2048 default).
        return replace(
            options,
            env={**options.env, **self.environment()},
            thinking=deepcopy(self.thinking),
            effort=None
            if self.thinking and self.thinking["type"] == "disabled"
            else options.effort,
        )

    def manifest(self):
        return {
            **native_token_budget(self.context_window, self.max_output_tokens),
            "supports_vision": self.supports_vision,
            "thinking": deepcopy(self.thinking),
        }
