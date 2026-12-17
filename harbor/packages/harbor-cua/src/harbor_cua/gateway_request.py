"""Model request settings injected by a cc-tito bypass gateway at startup."""

from __future__ import annotations

import argparse
import json


def request_value(value: str) -> str:
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError("model request value must not be empty")
    return value


def add_model_request_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--reasoning-effort",
        type=request_value,
        help="Model reasoning_effort injected by cc-tito bypass; omitted by default.",
    )
    parser.add_argument(
        "--user-id",
        type=request_value,
        help="Model request user_id injected by cc-tito bypass; omitted by default.",
    )


def model_request_extra_body(
    reasoning_effort: str | None = None, user_id: str | None = None
) -> dict[str, str]:
    """Keep backend-specific effort values; do not apply agent CLI defaults."""
    return {
        name: request_value(value)
        for name, value in (
            ("reasoning_effort", reasoning_effort),
            ("user_id", user_id),
        )
        if value is not None
    }


def extra_body_json(body: dict[str, str]) -> str:
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_model_request_arguments(parser)
    args = parser.parse_args()
    print(
        extra_body_json(model_request_extra_body(args.reasoning_effort, args.user_id))
    )


if __name__ == "__main__":
    main()
