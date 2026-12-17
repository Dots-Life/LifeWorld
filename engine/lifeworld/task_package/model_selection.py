"""Task-owned model aliases; endpoints and credentials belong to the controller."""

from copy import deepcopy
import re


MODEL_FIELDS = {
    "model",
    "actor_model",
    "judge_model",
    "actor_protocol",
    "judge_protocol",
    "actor_profiles",
}
MODEL_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")
PROFILE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def validate_model_selection(value):
    if type(value) is not dict or set(value) - MODEL_FIELDS:
        raise ValueError(
            "execution.models only accepts model aliases and role protocols"
        )
    for key in ("model", "actor_model", "judge_model"):
        if key in value and (
            type(value[key]) is not str or not MODEL_ALIAS.fullmatch(value[key])
        ):
            raise ValueError(f"execution.models.{key} requires a catalog model alias")
    if "actor_protocol" in value and value["actor_protocol"] != "anthropic":
        raise ValueError("Actor harness requires the anthropic protocol")
    if "judge_protocol" in value and (
        type(value["judge_protocol"]) is not str
        or value["judge_protocol"] not in {"anthropic", "openai", "responses"}
    ):
        raise ValueError("Unsupported Judge protocol")
    profiles = value.get("actor_profiles", {})
    if type(profiles) is not dict or len(profiles) > 64:
        raise ValueError(
            "execution.models.actor_profiles must be an object of at most 64 profiles"
        )
    for name, profile in profiles.items():
        if (
            type(name) is not str
            or not PROFILE_NAME.fullmatch(name)
            or name == "default"
        ):
            raise ValueError(
                "Named Actor profiles require distinct non-default profile names"
            )
        if type(profile) is not dict or set(profile) != {"model", "protocol"}:
            raise ValueError("An Actor profile requires only model and protocol")
        if type(profile["model"]) is not str or not MODEL_ALIAS.fullmatch(
            profile["model"]
        ):
            raise ValueError("Actor profile model must be a catalog alias")
        if profile["protocol"] != "anthropic":
            raise ValueError("Actor profiles require the anthropic protocol")
    return deepcopy(value)


def selected_actor_profiles(task):
    actors = task.get("actors", {})
    return {
        row["model_profile"]
        for row in [actors.get("principal", {}), *actors.get("instances", [])]
        if isinstance(row.get("model_profile"), str)
        and row["model_profile"] not in {"", "default"}
    }
