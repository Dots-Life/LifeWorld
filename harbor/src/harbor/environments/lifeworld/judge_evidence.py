"""Read-only, lossless paging for evidence that cannot fit a Judge prompt."""

from copy import deepcopy
import hashlib
import json

from harbor.models.trial.outcome import ModelServiceFaultError

READ = "read_judge_evidence"
SEARCH = "search_judge_evidence"
PAGE_CHARS = 8192
MAX_READ_ROUNDS = 24
DEFAULT_INPUT_BYTES = 65536


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _build_evidence_index(entry, source: str) -> dict | None:
    """Zero-LLM-cost structural directory with exact character offsets in ``source``."""
    target = entry.get("value") if isinstance(entry, dict) and "value" in entry else entry
    if isinstance(target, dict) and target:
        sections = []
        cursor = 0
        for k, v in list(target.items())[:24]:
            needle = json.dumps(str(k), ensure_ascii=False) + ":"
            pos = source.find(needle, cursor)
            if pos < 0:
                pos = source.find(needle)
            if pos >= 0:
                cursor = pos + len(needle)
            item: dict = {"key": str(k), "offset": pos if pos >= 0 else 0}
            if isinstance(v, list):
                item["items"] = len(v)
            elif isinstance(v, dict):
                item["fields"] = len(v)
            elif isinstance(v, str):
                item["chars"] = len(v)
            sections.append(item)
        return {"kind": "object", "keys": len(target), "sections": sections}
    if isinstance(target, list) and target:
        samples = []
        step = max(1, len(target) // 10)
        indices = sorted(set([*range(0, len(target), step), len(target) - 1]))[:12]
        for idx in indices:
            elem = target[idx]
            label = None
            if isinstance(elem, dict):
                for field in ("subject", "title", "id", "timestamp", "created_at", "date", "name"):
                    if elem.get(field):
                        label = f"{field}={str(elem[field])[:80]}"
                        break
            snippet = encoded(elem)[:48]
            pos = source.find(snippet)
            samples.append(
                {
                    "index": idx,
                    "offset": pos if pos >= 0 else 0,
                    **({"label": label} if label else {}),
                }
            )
        return {"kind": "array", "items": len(target), "samples": samples}
    return None


class JudgeEvidence:
    def __init__(
        self,
        evidence,
        *,
        inline_budget_bytes=DEFAULT_INPUT_BYTES,
        request_budget_bytes=DEFAULT_INPUT_BYTES,
    ):
        self.sources = {key: encoded(value) for key, value in evidence.items()}
        self.digests = {
            key: hashlib.sha256(source.encode()).hexdigest()
            for key, source in self.sources.items()
        }
        self.public = deepcopy(evidence)
        self.request_budget_bytes = request_budget_bytes
        self.cache = {}
        self.generation_reads = set()
        self.paged = set()
        self.reads = []
        self.model_requests = []
        self.seen = set()
        self.rounds = 0
        self.turns = []
        # Keep the complete evidence in the first request whenever it fits.
        # Page only the largest entries needed to bring the aggregate within
        # the available input budget; an 8 KB page is not a context limit.
        for key in sorted(
            self.sources, key=lambda k: len(self.sources[k].encode()), reverse=True
        ):
            if len(encoded(self.public).encode()) <= inline_budget_bytes:
                break
            source = self.sources[key]
            self.paged.add(key)
            entry = evidence[key]
            index = _build_evidence_index(entry, source)
            self.public[key] = {
                "storage": "paged_evidence",
                "characters": len(source),
                "sha256": self.digests[key],
                "evidence_class": entry.get("evidence_class", "unspecified")
                if isinstance(entry, dict)
                else "unspecified",
                "description": str(entry.get("description", ""))[:512]
                if isinstance(entry, dict)
                else "",
                **({"index": index} if index is not None else {}),
                "read_with": READ,
                "search_with": SEARCH,
            }

    @property
    def instructions(self):
        if not self.paged:
            return ""
        return (
            "\nLarge evidence entries are paged original JSON, not missing evidence. "
            "Read or search paged entries as needed for the rubric. Offsets count Unicode "
            "characters. Search is literal and returns locations in the original. "
            "Read surrounding pages to check context and contradictions. A single "
            "page or search does not establish that a fact is absent from the entire "
            "source. Pages are retained while the model input budget permits; "
            "avoid rereading pages already present. At most 24 turns that read new "
            "pages or searches are available. Cite the original evidence "
            "keys. Keep reasons concise; only submit_judge_result assigns scores."
        )

    def tools(self, protocol):
        if not self.paged:
            return []
        schemas = [
            (
                READ,
                "Read an exact page of an original evidence entry.",
                {
                    "key": {"type": "string", "enum": sorted(self.sources)},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_CHARS},
                },
            ),
            (
                SEARCH,
                "Find literal text and its exact offsets in original evidence.",
                {
                    "key": {"type": "string", "enum": sorted(self.sources)},
                    "query": {"type": "string", "minLength": 1, "maxLength": 128},
                    "offset": {"type": "integer", "minimum": 0},
                },
            ),
        ]
        result = []
        for name, description, fields in schemas:
            schema = {
                "type": "object",
                "additionalProperties": False,
                "required": list(fields),
                "properties": fields,
            }
            if protocol == "anthropic":
                result.append(
                    {"name": name, "description": description, "input_schema": schema}
                )
            else:
                tool = {
                    "name": name,
                    "description": description,
                    "parameters": schema,
                    "strict": True,
                }
                result.append(
                    {"type": "function", "function": tool}
                    if protocol == "openai"
                    else {"type": "function", **tool}
                )
        return result

    def reset(self):
        self.seen.clear()
        self.rounds = 0
        self.generation_reads.clear()
        self.turns.clear()

    def execute(self, name, arguments):
        try:
            if name not in {READ, SEARCH}:
                raise ValueError("unknown evidence-reader tool")
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
            fields = {"key", "offset", "limit" if name == READ else "query"}
            if not isinstance(args, dict) or set(args) != fields:
                raise ValueError("invalid evidence-reader arguments")
            key, offset = args["key"], args["offset"]
            if (
                not isinstance(key, str)
                or key not in self.sources
                or type(offset) is not int
                or offset < 0
            ):
                raise ValueError("unknown evidence key or invalid offset")
            source = self.sources[key]
            signature = (
                name,
                key,
                offset,
                encoded(args.get("limit" if name == READ else "query")),
            )
            cached = signature in self.cache
            if offset > len(source):
                raise ValueError("offset exceeds the original evidence length")
            if cached:
                result = deepcopy(self.cache[signature])
            else:
                if name == READ:
                    limit = args["limit"]
                    if type(limit) is not int or not 1 <= limit <= PAGE_CHARS:
                        raise ValueError("invalid evidence page size")
                    end = min(offset + limit, len(source))
                    result = {
                        "key": key,
                        "offset": offset,
                        "text": source[offset:end],
                        "next_offset": end if end < len(source) else None,
                        "characters": len(source),
                    }
                else:
                    query = args["query"]
                    if not isinstance(query, str) or not 1 <= len(query) <= 128:
                        raise ValueError("invalid literal search")
                    matches, cursor = [], offset
                    while len(matches) < 5:
                        found = source.find(query, cursor)
                        if found < 0:
                            break
                        start = max(0, found - 250)
                        matches.append(
                            {
                                "offset": found,
                                "excerpt_offset": start,
                                "text": source[start : found + len(query) + 250],
                            }
                        )
                        cursor = found + len(query)
                    result = {
                        "key": key,
                        "matches": matches,
                        "characters": len(source),
                        "next_offset": cursor
                        if len(matches) == 5 and cursor < len(source)
                        else None,
                    }
                self.cache[signature] = deepcopy(result)
            self.generation_reads.add(signature)
            self.seen.add(key)
            result["inspected_keys"] = sorted(self.seen)
            self.reads.append(
                {
                    "tool": name,
                    "cached": cached,
                    "arguments": deepcopy(args),
                    "source_sha256": self.digests[key],
                    "result_sha256": hashlib.sha256(
                        encoded(result).encode()
                    ).hexdigest(),
                }
            )
            return result
        except (ValueError, TypeError, KeyError) as error:
            return {"error": str(error)}

    def continue_reading(self, body, payload, protocol):
        if not self.paged:
            return False
        if protocol == "openai":
            choices = payload.get("choices") or []
            if len(choices) != 1 or choices[0].get("finish_reason") != "tool_calls":
                return False
            message = choices[0].get("message") or {}
            calls = message.get("tool_calls") or []
            normalized = [
                (
                    c.get("id"),
                    (c.get("function") or {}).get("name"),
                    (c.get("function") or {}).get("arguments"),
                )
                for c in calls
            ]
        elif protocol == "anthropic":
            if payload.get("stop_reason") != "tool_use":
                return False
            calls = [
                b for b in payload.get("content", []) if b.get("type") == "tool_use"
            ]
            normalized = [(c.get("id"), c.get("name"), c.get("input")) for c in calls]
        else:
            if payload.get("status") != "completed":
                return False
            calls = [
                b for b in payload.get("output", []) if b.get("type") == "function_call"
            ]
            normalized = [
                (c.get("call_id"), c.get("name"), c.get("arguments")) for c in calls
            ]
        if not normalized or any(
            name not in {READ, SEARCH} for _, name, _ in normalized
        ):
            return False
        if any(
            not isinstance(identity, str) or not identity
            for identity, _, _ in normalized
        ):
            return False
        if len(normalized) > 16 or any(
            len(encoded(arguments)) > 4096 for _, _, arguments in normalized
        ):
            return False
        previous_reads = len(self.generation_reads)
        outputs = [encoded(self.execute(name, args)) for _, name, args in normalized]
        if len(self.generation_reads) > previous_reads:
            self.rounds += 1
        if self.rounds > MAX_READ_ROUNDS:
            raise ModelServiceFaultError(
                "Judge exceeded its evidence-reading budget",
                code="judge_evidence_read_limit",
            )
        if protocol == "openai":
            history = body["messages"]
            start = len(history)
            body["messages"].append(deepcopy(message))
            rows = [
                {"role": "tool", "tool_call_id": identity, "content": output}
                for (identity, _, _), output in zip(normalized, outputs, strict=True)
            ]
            body["messages"].extend(rows)
        elif protocol == "anthropic":
            history = body["messages"]
            start = len(history)
            body["messages"].append(
                {"role": "assistant", "content": deepcopy(payload["content"])}
            )
            rows = [
                {"type": "tool_result", "tool_use_id": identity, "content": output}
                for (identity, _, _), output in zip(normalized, outputs, strict=True)
            ]
            body["messages"].append({"role": "user", "content": rows})
        else:
            history = body["input"]
            start = len(history)
            body["input"].extend(deepcopy(payload["output"]))
            rows = [
                {"type": "function_call_output", "call_id": identity, "output": output}
                for (identity, _, _), output in zip(normalized, outputs, strict=True)
            ]
            body["input"].extend(rows)
        self.turns.append(len(history) - start)
        # Preserve all earlier evidence and reasoning while it fits. If the
        # actual request approaches the input budget, evict complete exchanges
        # only, so tool results never outlive their corresponding calls.
        while (
            len(self.turns) > 1
            and len(encoded(body).encode()) > self.request_budget_bytes
        ):
            count = self.turns.pop(0)
            base = 2 if protocol == "openai" else 1
            del history[base : base + count]
        return True

    def budget_exhausted(self) -> bool:
        return bool(self.paged) and self.rounds >= MAX_READ_ROUNDS

    def force_submit_nudge(
        self, body, protocol, submit_tool_name: str, reason: str
    ) -> None:
        """Preserve inspected pages and nudge the Judge to call submit_judge_result."""
        tools = body.get("tools")
        if isinstance(tools, list):
            if protocol == "openai":
                body["tools"] = [
                    tool
                    for tool in tools
                    if (tool.get("function") or {}).get("name") == submit_tool_name
                ]
            else:
                body["tools"] = [
                    tool for tool in tools if tool.get("name") == submit_tool_name
                ]
        if protocol == "anthropic":
            body["tool_choice"] = {"type": "tool", "name": submit_tool_name}
        elif protocol == "responses":
            body["tool_choice"] = {"type": "function", "name": submit_tool_name}
        else:
            body["tool_choice"] = {
                "type": "function",
                "function": {"name": submit_tool_name},
            }
        notice = (
            f"Your previous response did not submit a valid {submit_tool_name} tool call "
            f"({reason[:300]}). Keep all evidence you already read in mind and call "
            f"{submit_tool_name} exactly once now."
        )
        if protocol == "openai":
            body["messages"].append({"role": "user", "content": notice})
        elif protocol == "anthropic":
            last = body["messages"][-1] if body.get("messages") else None
            if (
                isinstance(last, dict)
                and last.get("role") == "user"
                and isinstance(last.get("content"), list)
            ):
                last["content"].append({"type": "text", "text": notice})
            else:
                body["messages"].append({"role": "user", "content": notice})
        else:
            body["input"].append({"role": "user", "content": notice})

    def enforce_submission(self, body, protocol, submit_tool_name: str) -> None:
        """Drop reader tools once the read budget is spent so the next turn submits."""
        if not self.budget_exhausted():
            return
        tools = body.get("tools")
        if isinstance(tools, list):
            if protocol == "openai":
                body["tools"] = [
                    tool
                    for tool in tools
                    if (tool.get("function") or {}).get("name") == submit_tool_name
                ]
            else:
                body["tools"] = [
                    tool for tool in tools if tool.get("name") == submit_tool_name
                ]
        if protocol == "anthropic":
            body["tool_choice"] = {"type": "tool", "name": submit_tool_name}
        elif protocol == "responses":
            body["tool_choice"] = {"type": "function", "name": submit_tool_name}
        notice = (
            f"Evidence-reading budget ({MAX_READ_ROUNDS} rounds) has been reached. "
            f"Do not request additional evidence pages; call {submit_tool_name} now "
            "with your final verdict based on the evidence already inspected."
        )
        if protocol == "openai":
            body["messages"].append({"role": "user", "content": notice})
        elif protocol == "anthropic":
            last = body["messages"][-1] if body.get("messages") else None
            if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), list):
                last["content"].append({"type": "text", "text": notice})
            else:
                body["messages"].append({"role": "user", "content": notice})
        else:
            body["input"].append({"role": "user", "content": notice})
