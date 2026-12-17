"""Ordinary desktop profile with explicit completion and async questions."""

from harbor_cua.harness_profile import ClaudeHarnessProfile, HarnessToolPolicy
from .turn_protocol import TURN_INSTRUCTIONS, profile_revision

PROFILE = ClaudeHarnessProfile(
    profile_id="ordinary-desktop-natural",
    cli_version="2.1.170",
    revision_factory=lambda: profile_revision(__file__),
    tool_policy=HarnessToolPolicy(
        None,
        disallowed_tools=("WebSearch", "WebFetch"),
        append_system_prompt=TURN_INSTRUCTIONS,
    ),
    working_directory=None,
    natural_user_turns=True,
    natural_text_termination=True,
    manifest_metadata={
        "completion": "contains_marker_[DONE]",
        "failure": "contains_marker_[INFEASIBLE]",
        "natural_user_turn_protocol": "native-question-tools",
        "untagged_natural_text": "user-simulator-phase-delivery",
    },
)
