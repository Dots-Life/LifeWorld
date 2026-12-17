"""Read-only, explicitly lossy presentation of ATIF plus native display metadata.

This is a sibling of the existing renderer, never an ATIF writer or a harness
adapter. Group members retain source step/call identities. OpenHands metadata
only labels an already-recorded tool; it cannot add an action or mark it done.
"""

from functools import lru_cache
import json
import os
from pathlib import Path
import stat as stat_module

MAX_NATIVE_BYTES = 64 * 1024 * 1024
MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_TEXT_CHARS = 16000


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            item["text"] for item in value
            if isinstance(item, dict) and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )
    return ""


def _clip(text):
    return {"text": text[:MAX_TEXT_CHARS], "characters": len(text),
            "truncated": len(text) > MAX_TEXT_CHARS}


@lru_cache(maxsize=8)
def _openhands_metadata(path, size, mtime, inode):
    del mtime, inode  # Their identity invalidates the read-only cache.
    hints, conflicts, warnings = {}, set(), []
    remaining = min(size, MAX_NATIVE_BYTES)
    line_number = 0
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat_module.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("native metadata source is not a regular file")
        while remaining > 0:
            line = stream.readline(min(MAX_RECORD_BYTES + 1, remaining))
            if not line:
                break
            remaining -= len(line)
            line_number += 1
            if len(line) > MAX_RECORD_BYTES:
                warnings.append("原生记录包含超出预览上限的行；该行的展示元数据未读取。")
                while line and not line.endswith(b"\n") and remaining:
                    line = stream.readline(min(MAX_RECORD_BYTES + 1, remaining))
                    remaining -= len(line)
                continue
            if not line.endswith(b"\n"):
                warnings.append("原生记录末行尚不完整，等待下一次快照。")
                break
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                warnings.append("存在无法解析的原生行；请查看原生事件文件。")
                continue
            if not isinstance(row, dict):
                continue
            params = row.get("params")
            event = params.get("event") if isinstance(params, dict) else None
            if not isinstance(event, dict):
                continue
            if row.get("method") != "event" or event.get("kind") != "ActionEvent":
                continue
            call_id = event.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            hint = {
                "event_id": event.get("id"), "call_id": call_id,
                "response_id": event.get("llm_response_id"),
                "summary": _text(event.get("summary")),
                "thought": _text(event.get("thought")),
                "native_line": line_number,
            }
            old = hints.get(call_id)
            if old and any(old[k] != hint[k] for k in ("event_id", "response_id", "summary", "thought")):
                conflicts.add(call_id)
            hints[call_id] = hint
    for call_id in conflicts:
        hints.pop(call_id, None)
    if conflicts:
        warnings.append("部分原生调用身份存在冲突，未将其说明绑定到工具。")
    if size > MAX_NATIVE_BYTES:
        warnings.append("原生元数据仅扫描前 64 MiB；完整记录保留在原生事件文件。")
    return hints, sorted(set(warnings))


def _clock(step):
    extra = step.get("extra") or {}
    world = extra.get("time_basis") == "world" and bool(extra.get("native_source_id"))
    return {"time": step.get("timestamp"), "time_basis": "world" if world else "recorded",
            "native_source_id": extra.get("native_source_id")}


def _category(name):
    lower = name.lower()
    if any(word in lower for word in ("askuserquestion", "request_user_input", "chat_with_user", "ask_user")):
        return "用户交互", True
    if any(word in lower for word in ("approval", "permission", "elicitation")):
        return "确认与授权", True
    if any(word in lower for word in ("browser", "playwright")):
        return "浏览器", False
    if any(word in lower for word in ("computer", "desktop", "screenshot", "cua")):
        return "桌面", False
    if any(word in lower for word in ("shell", "terminal", "bash", "exec_command", "write_stdin")):
        return "命令执行", False
    if any(word in lower for word in ("search", "web")):
        return "检索", False
    if any(word in lower for word in ("read", "write", "file", "patch", "edit")):
        return "文件操作", False
    return "工具操作", False


def _action(call, navigation):
    """Describe recorded input, never infer page contents or navigation success."""
    name = str(call.get("function_name") or "").lower()
    args = call.get("arguments")
    if not isinstance(args, dict):
        return None
    if "key" in name:
        keys = args.get("keys") or []
        if isinstance(keys, str):
            keys = [keys]
        keys = [str(key).lower() for key in keys]
        if set(keys) in ({"ctrl", "l"}, {"control", "l"}, {"alt", "d"}):
            navigation["address_bar"] = True
            navigation["typed"] = None
        if keys in (["enter"], ["return"]) and navigation.get("address_bar"):
            url = navigation.get("typed")
            navigation["address_bar"] = False
            if url:
                action = {"kind": "navigation_request", "label": "地址栏输入并按 Enter",
                          "url": url, "previous_requested_url": navigation.get("previous_url"),
                          "evidence": "recorded_keyboard_input", "loaded": None}
                navigation["previous_url"] = url
                return action
        return {"kind": "shortcut", "label": "按键", "detail": " + ".join(keys)}
    if "click" in name:
        navigation["address_bar"] = False
        coordinate = args.get("coordinate") or args.get("position")
        return {"kind": "click", "label": "鼠标点击", "coordinate": coordinate,
                "detail": str(coordinate) if coordinate is not None else "目标见源步骤"}
    if any(word in name for word in ("type", "fill", "paste")):
        text = args.get("text", args.get("value"))
        if navigation.get("address_bar") and isinstance(text, str) and text.startswith(
                ("http://", "https://", "chrome://", "view-source:", "file://")):
            navigation["typed"] = text[:2000]
            return {"kind": "address_bar_input", "label": "地址栏输入",
                    "url": text[:2000], "evidence": "preceding_address_bar_shortcut"}
        return {"kind": "text_input", "label": "输入内容", "detail": "内容与焦点见源步骤"}
    if "browser" in name and any(word in name for word in ("goto", "navigate", "open")):
        url = args.get("url")
        if isinstance(url, str):
            action = {"kind": "navigation_request", "label": "浏览器导航请求",
                      "url": url[:2000], "previous_requested_url": navigation.get("previous_url"),
                      "evidence": "recorded_browser_call", "loaded": None}
            navigation["previous_url"] = url[:2000]
            return action
    if "scroll" in name:
        return {"kind": "scroll", "label": "滚动", "detail": str(args.get("direction", ""))}
    return None


def build_progress(trajectory, agent_dir):
    model = {
        "format": "key-progress-projection", "derived": True, "reversible": False,
        "available": False, "source": "ATIF", "items": [], "warnings": [],
        "omissions": ["不包含全部原生事件、工具载荷、附件字节与用量字段。",
                      "仅作阅读投影，不能用于还原或替换 ATIF / Raw data。"],
    }
    if not isinstance(trajectory, dict) or not isinstance(trajectory.get("steps"), list):
        model["warnings"] = ["当前没有可读取的 ATIF；请使用现有渲染视图或原始记录。"]
        return model
    steps = trajectory["steps"]
    identities = [step.get("step_id") for step in steps if isinstance(step, dict)]
    if len(identities) != len(steps) or any(type(i) is not int or i < 1 for i in identities) or len(set(identities)) != len(identities):
        model["warnings"] = ["ATIF 步骤身份缺失或重复，未生成关键进展投影。"]
        return model
    call_ids = [c.get("tool_call_id") for s in steps for c in s.get("tool_calls") or []]
    if any(not isinstance(i, str) or not i for i in call_ids) or len(set(call_ids)) != len(call_ids):
        model["warnings"] = ["ATIF 工具调用身份缺失或重复，未生成关键进展投影。"]
        return model
    model.update(available=True, source_step_count=len(steps), source_call_count=len(call_ids),
                 source_step_ids=identities, source_schema=trajectory.get("schema_version"),
                 run_complete=(trajectory.get("extra") or {}).get("run_complete") is True)
    hints = {}
    if (trajectory.get("agent") or {}).get("name") == "openhands-sdk":
        path = Path(agent_dir) / "native-events.jsonl"
        if path.is_file() and not path.is_symlink() and not Path(agent_dir).is_symlink():
            stat = path.stat()
            try:
                hints, warnings = _openhands_metadata(str(path.absolute()), stat.st_size, stat.st_mtime_ns, stat.st_ino)
                model["warnings"].extend(warnings)
                model["native_metadata_source"] = {"file": path.name, "bytes_at_read": stat.st_size}
            except OSError:
                model["warnings"].append("原生记录在读取时不可用，未补充动作说明。")
        else:
            model["warnings"].append("原生 OpenHands 记录不可用，未补充动作说明。")
    items, pending = model["items"], []
    omitted_steps, truncated = 0, 0
    previous_scope = None
    navigation = {}

    def flush():
        if not pending:
            return
        counts = {"returned": 0, "error": 0, "pending": 0}
        categories = []
        for tool in pending:
            counts[tool["status"]] += 1
            if tool["category"] not in categories:
                categories.append(tool["category"])
        items.append({"kind": "activity", "key": "activity:" + pending[0]["call_id"],
                      "tools": list(pending), "counts": counts, "categories": categories,
                      "first_step_id": pending[0]["source_step_id"],
                      "last_step_id": pending[-1]["source_step_id"]})
        pending.clear()

    def message(kind, text, step, **extra):
        nonlocal truncated
        flush()
        content = _clip(text)
        truncated += int(content["truncated"])
        items.append({"kind": kind, "key": kind + ":" + str(step["step_id"]) + ":" + str(extra.get("call_id", "")),
                      "source_step_id": step["step_id"], **_clock(step), **content, **extra})

    for step in steps:
        extra = step.get("extra") or {}
        scope = (extra.get("agent_id"), extra.get("parent_tool_use_id"), extra.get("session_id"), extra.get("turn_id"))
        if scope != previous_scope:
            flush()
            navigation.clear()
        previous_scope = scope
        source = step.get("source")
        if source not in {"agent", "user"}:
            flush()
            omitted_steps += 1
            continue
        body = _text(step.get("message"))
        parts = step.get("message")
        attachments = sum(isinstance(p, dict) and p.get("type") != "text" for p in parts) if isinstance(parts, list) else 0
        if body.strip() or attachments:
            phase = (step.get("extra") or {}).get("phase")
            message("user" if source == "user" else "assistant", body, step,
                    phase=phase if phase in {"commentary", "partial_answer", "final_answer"} else None,
                    attachments=attachments)
        reasoning = _text(step.get("reasoning_content"))
        if reasoning.strip():
            message("reasoning", reasoning, step)
        for call in step.get("tool_calls") or []:
            call_id = call["tool_call_id"]
            hint = hints.get(call_id, {})
            # Action.thought is not a public MessageEvent. Keep it attached to
            # its call, expandable inside the group, rather than turning every
            # per-action thought into an invented top-level progress update.
            thought = _clip(hint.get("thought", ""))
            truncated += int(thought["truncated"])
            results = [r for r in (step.get("observation") or {}).get("results") or []
                       if r.get("source_call_id") == call_id]
            extra = step.get("extra") or {}
            error = bool(extra.get("tool_result_is_error"))
            error_text = "\n".join(_text(row.get("content")) for row in results) if error else ""
            status = "error" if error else "returned" if results else "pending"
            category, attention = _category(str(call.get("function_name") or ""))
            if error or attention or (pending and pending[-1]["category"] != category):
                flush()
            summary = _clip(hint.get("summary", ""))
            truncated += int(summary["truncated"])
            pending.append({"call_id": call_id, "source_step_id": step["step_id"],
                            "name": call.get("function_name") or "未命名工具", "category": category,
                            "status": status, "attention": attention, "action": _action(call, navigation), **_clock(step),
                            "error_excerpt": error_text[:800], "error_excerpt_truncated": len(error_text) > 800,
                            "summary": summary["text"], "summary_truncated": summary["truncated"],
                            "summary_source": "OpenHands ActionEvent.summary" if summary["text"] else None,
                            "thought": thought["text"], "thought_truncated": thought["truncated"],
                            "thought_source": "OpenHands ActionEvent.thought" if thought["text"] else None,
                            "native_event_id": hint.get("event_id"), "native_line": hint.get("native_line"),
                            "result_time": extra.get("tool_result_at") if extra.get("tool_result_time_basis") == "world" else None})
            if error or attention:
                flush()
    flush()
    if omitted_steps:
        model["warnings"].append(f"{omitted_steps} 个系统 / 非对话步骤未在此投影展示；ATIF 保留原记录。")
    if truncated:
        model["warnings"].append(f"{truncated} 段长文本仅预览前 {MAX_TEXT_CHARS} 字符；请按源步骤查看原文。")
    model["display_item_count"] = len(items)
    model["native_summary_count"] = sum(bool(tool["summary"]) for item in items for tool in item.get("tools", []))
    model["native_thought_count"] = sum(bool(tool["thought"]) for item in items for tool in item.get("tools", []))
    return model
