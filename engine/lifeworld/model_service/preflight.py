"""Check native LiteLLM routes before exposing controller launch choices."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx

from lifeworld.model_service.configuration import ENDPOINT_PROTOCOLS, model_digest
from lifeworld.model_service.dump import register_identity, write_json

# Thinking models consume this allowance before emitting the tool arguments.
# A 128-token probe can truncate a healthy route before its first tool call.
PROBE_OUTPUT_TOKENS = 2048


PROBE_TIMEOUT_SECONDS = 60
PROBE_MAX_ATTEMPTS = 3
PROBE_RETRY_STATUS_CODES = frozenset({429, 499, 500, 502, 503, 504})
PROBE_RETRY_BACKOFF_SECONDS = (2.0, 5.0)


async def probe(client, url, token, model, endpoint, *, pdf_code=None):
    # Transport keep-alives are not model progress. Bound the entire probe,
    # including connection, headers and the streaming body.
    async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
        return await _probe_stream(
            client, url, token, model, endpoint, pdf_code=pdf_code
        )


async def _probe_stream(client, url, token, model, endpoint, *, pdf_code=None):
    schema = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    }
    function = {
        "name": "echo",
        "description": "Return the supplied value",
        "parameters": schema,
    }
    body = {"model": model, "stream": True}
    if endpoint == "/v1/responses":
        body.update(
            input="Call echo with value OK.",
            reasoning={"effort": "medium"},
            max_output_tokens=PROBE_OUTPUT_TOKENS,
            tools=[{"type": "function", **function}],
            tool_choice="auto",
        )
    else:
        body.update(
            messages=[{"role": "user", "content": "Call echo with value OK."}],
            max_tokens=PROBE_OUTPUT_TOKENS,
        )
        if endpoint == "/v1/messages":
            body.update(
                tools=[
                    {
                        "name": "echo",
                        "description": function["description"],
                        "input_schema": schema,
                    }
                ],
                tool_choice={"type": "auto"},
            )
        else:
            body.update(
                tools=[{"type": "function", "function": function}],
                tool_choice="auto",
            )
    if pdf_code is not None:
        from lifeworld.model_service.pdf_probe import document_messages

        if endpoint != "/v1/messages":
            raise ValueError("native PDF probe requires the Messages endpoint")
        body["messages"] = document_messages(pdf_code)
    tool_arguments = ""
    tool_seen = False
    terminal = False
    count = 0
    async with client.stream(
        "POST",
        url.rstrip("/") + endpoint,
        json=body,
        headers={"Authorization": "Bearer " + token},
    ) as response:
        status = response.status_code
        if status != 200:
            return {"ok": False, "status_code": status}
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            count += 1
            if data == "[DONE]":
                terminal = True
            else:
                event = json.loads(data)
                delta = event.get("delta")
                if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                    tool_arguments += delta["partial_json"]
                terminal |= event.get("type") in {"message_stop", "response.completed"}
                tool_seen |= event.get("content_block", {}).get("type") == "tool_use"
                tool_seen |= event.get("item", {}).get("type") == "function_call"
                tool_seen |= any(
                    choice.get("delta", {}).get("tool_calls")
                    for choice in event.get("choices", [])
                )
    pdf_ok = True
    if pdf_code is not None:
        arguments = json.loads(tool_arguments)
        pdf_ok = isinstance(arguments, dict) and arguments.get("value") == pdf_code
    return {
        "ok": terminal and tool_seen and count > 1 and pdf_ok,
        "status_code": status,
        "events": count,
    }


async def inspect_catalog(state, url, models):
    results = {}
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:

        async def inspect_model(index, row):
            model = row["model_name"]
            token = register_identity(
                state, trial="preflight", principal="preflight", model=model
            )

            async def checked(endpoint, *, pdf_code=None):
                last = {"ok": False, "error_type": "UnknownError"}
                for attempt in range(PROBE_MAX_ATTEMPTS):
                    try:
                        res = await probe(
                            client, url, token, model, endpoint, pdf_code=pdf_code
                        )
                    except (httpx.HTTPError, ValueError, TimeoutError) as error:
                        res = {"ok": False, "error_type": type(error).__name__}
                    if res.get("ok"):
                        return res
                    last = res
                    retryable = (
                        res.get("status_code") in PROBE_RETRY_STATUS_CODES
                        or res.get("error_type") in {"TimeoutError", "ReadTimeout", "ConnectTimeout", "RemoteProtocolError"}
                    )
                    if not retryable or attempt + 1 >= PROBE_MAX_ATTEMPTS:
                        return last
                    delay = PROBE_RETRY_BACKOFF_SECONDS[
                        min(attempt, len(PROBE_RETRY_BACKOFF_SECONDS) - 1)
                    ]
                    await asyncio.sleep(delay)
                return last

            # Probe endpoints sequentially per model so a multi-protocol model
            # (e.g. openai + anthropic + responses) does not burst upstream TPM
            # limits during gateway startup preflight.
            checks = {}
            for endpoint in row["model_info"]["supported_endpoints"]:
                checks[endpoint] = await checked(endpoint)
            pdf_result = None
            if (
                row["model_info"].get("supports_pdf_input") is True
                and row["litellm_params"]["model"].startswith("anthropic/")
                and "/v1/messages" in checks
            ):
                pdf_result = await checked(
                    "/v1/messages", pdf_code="PDF" + uuid4().hex[:12].upper()
                )
            protocols = [
                {"protocol": ENDPOINT_PROTOCOLS[endpoint], **result}
                for endpoint, result in checks.items()
            ]
            pdf_check = (
                pdf_result
                if pdf_result is not None
                else {"ok": False, "reason": "native PDF input is not declared"}
            )
            write_json(
                state / f"preflight-{index}.json",
                {"protocols": protocols, "native_pdf": pdf_check},
            )
            passed = [row["protocol"] for row in protocols if row["ok"]]
            results[model] = {
                "digest": model_digest(row),
                "protocols": passed,
                "native_pdf": pdf_check["ok"],
                "unavailable_reason": None if passed else "当前模型接口预检未通过",
            }

        async with asyncio.TaskGroup() as group:
            for index, row in enumerate(models):
                group.create_task(inspect_model(index, row))
    write_json(state / "availability.json", results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--default", required=True)
    args = parser.parse_args()
    models = json.loads((args.state / "models.json").read_text())
    if args.default not in {row["model_name"] for row in models}:
        parser.error("default model is absent from the catalog")
    asyncio.run(inspect_catalog(args.state, args.url, models))


if __name__ == "__main__":
    main()
