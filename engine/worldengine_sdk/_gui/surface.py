from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SectionSpec:
    key: str
    label: str
    intro: str
    catalog_fields: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    empty_text: str = "暂无相关内容"


@dataclass(frozen=True)
class ActionOutcome:
    result: Any
    redirect: str = ""
    tool_name: str | None = None
    interaction_kind: str = "command"
    success_transition: str = "detail"
