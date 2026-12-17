"""Model window accounting shared by native desktop and tool-only agents."""

MIN_INPUT_BUDGET = 16384


def validate_token_limits(limits: dict) -> dict[str, int]:
    if (
        not isinstance(limits, dict)
        or set(limits) != {"context_window", "max_output_tokens"}
        or any(type(value) is not int or value <= 0 for value in limits.values())
        or limits["max_output_tokens"] >= limits["context_window"]
    ):
        raise ValueError(
            "native model token limits require positive context_window and "
            "max_output_tokens with room for input"
        )
    return dict(limits)


def native_token_budget(context_window, max_tokens):
    """Reserve generation and estimation overhead before native compaction.

    This is the existing OpenClaw/DSH window calculation. Claude uses the same
    input share as its explicit auto-compaction window.
    """
    limits = validate_token_limits(
        {"context_window": context_window, "max_output_tokens": max_tokens}
    )
    margin = max(limits["context_window"] // 8, 8192)
    input_budget = limits["context_window"] - limits["max_output_tokens"] - margin
    if input_budget < MIN_INPUT_BUDGET:
        raise ValueError(
            "native model token limits leave too little input budget after "
            "reserving the output budget"
        )
    return {**limits, "safety_margin": margin, "input_budget": input_budget}


def openclaw_token_budget(context_window, max_tokens):
    """OpenClaw window with a per-turn output share and early compaction.

    OpenClaw's tool-loop guard compares a character-based estimate of the
    history (which counts base64 images and long tool results generously)
    against ``contextWindow`` and aborts the turn with "Context overflow ...
    during tool loop". Reserving the model's full ``max_output_tokens``
    (131072 for qwen3.8-flash) inside a 262144 window left a 98304-token
    window, and real requests of 53k-128k tokens tripped the guard before
    compaction ran (R191/R193c, 31 Trials).

    * One turn never needs the whole declared output: cap it at 1/8 of the
      window (the same share as the margin).
    * Compaction starts a quarter-window before the guard, leaving room for
      the estimator's overcount of images and tool results.
    """
    limits = validate_token_limits(
        {"context_window": context_window, "max_output_tokens": max_tokens}
    )
    turn_output = min(limits["max_output_tokens"], max(limits["context_window"] // 8, 8192))
    budget = native_token_budget(limits["context_window"], turn_output)
    # v3.6 I-8 (R195): OpenClaw 2026.4.15's tool-loop guard
    # (pi-embedded-runner/tool-result-context-guard.ts) throws when
    #   sum(estimateChars) > model.contextWindow * 4 * 0.9
    # where every tool-result char counts twice and every image block counts
    # 8000 chars (16000 inside a tool result) whatever its size. Screenshot
    # loops therefore trip it at ~44 images on a 196608 window while the real
    # request is ~90k tokens. The guard reads ``contextWindow``; compaction and
    # pruning read ``contextTokens`` (resolveContextWindowInfo). So give the
    # guard the full window less this turn's output and a small margin, and
    # keep compaction on the conservative input budget.
    guard_window = limits["context_window"] - turn_output - max(limits["context_window"] // 32, 4096)
    return {
        **budget,
        "max_output_tokens": turn_output,
        "declared_max_output_tokens": limits["max_output_tokens"],
        "compaction_reserve": max(budget["input_budget"] // 4, budget["safety_margin"]),
        "guard_window": max(guard_window, budget["input_budget"]),
    }


def dsh_token_budget(context_window, max_tokens):
    """DSH window with a per-turn output share.

    DSH clamps each turn's ``max_tokens`` to ``contextWindow - estimated_prompt``
    using a character/image estimate that overcounts desktop screenshots.
    Reserving the model's full declared ``max_output_tokens`` (e.g. 131072 inside
    a 262144 window) shrank ``contextWindow`` to 98304 while keeping ``maxTokens``
    at 131072, squeezing per-turn ``max_tokens`` down to ~1.4k before compaction
    fired and terminating mid-response with ``{"kind": "max-tokens"}``.
    Cap per-turn output at 1/8 of the window (same share as OpenClaw/OpenCode),
    so the 20% headroom above DSH's 80% compaction threshold always exceeds
    ``maxTokens``.
    """
    limits = validate_token_limits(
        {"context_window": context_window, "max_output_tokens": max_tokens}
    )
    turn_output = min(limits["max_output_tokens"], max(limits["context_window"] // 8, 8192))
    budget = native_token_budget(limits["context_window"], turn_output)
    return {
        **budget,
        "max_output_tokens": turn_output,
        "declared_max_output_tokens": limits["max_output_tokens"],
    }


def opencode_token_budget(context_window, max_tokens):
    """OpenCode limits that compact well before the upstream window.

    OpenCode 1.18 compacts after a turn when used tokens reach
      usable = limit.input - compaction.reserved   (limit.input set), else
      usable = limit.context - min(limit.output, 32000).
    With only ``limit.context`` (524288) a single turn that adds tool results
    or screenshots jumps from below ~492k straight past the upstream limit
    (R195: 571k, 629k, 747k requests rejected). Declare ``limit.input`` as the
    window less the per-turn output and margin, and reserve a quarter of it so
    compaction runs while a full extra turn still fits (v3.6 I-8).
    """
    limits = validate_token_limits(
        {"context_window": context_window, "max_output_tokens": max_tokens}
    )
    turn_output = min(limits["max_output_tokens"], max(limits["context_window"] // 8, 8192))
    budget = native_token_budget(limits["context_window"], turn_output)
    compaction_reserved = max(budget["input_budget"] // 4, budget["safety_margin"])
    return {
        "context_window": limits["context_window"],
        "max_output_tokens": turn_output,
        "declared_max_output_tokens": limits["max_output_tokens"],
        "input_limit": budget["input_budget"],
        "compaction_reserved": compaction_reserved,
        # v3.6 I-8 (R197d): OpenCode's summarizer request inlines every
        # reasoning part verbatim although ordinary turns never replay it, so
        # it was not bounded by the compaction threshold (1,174,299-token
        # summary request at a ~280k compaction point). Keep at most one
        # reserve's worth of reasoning characters (<= ~1/4 token each for
        # Latin text, ~1 token each for CJK) in the summary transcript.
        "summary_reasoning_chars": compaction_reserved,
    }


# v3.6 F-3: provider identity written into native client configuration. It is
# visible to an agent that reads its own client config, so it names an
# ordinary self-hosted model endpoint rather than our gateway.
PROVIDER_ID = "local"
PROVIDER_LABEL = "Local Models"
