"""Build-time quality contracts for Agent-visible Task Package authoring.

The instruction contract deliberately recognises narrow, structured benchmark
scaffolding.  It does not maintain a list of product, merchant, organization,
or App names: mentioning a real service is not itself evidence of a tutorial.

Product discoverability is validated from the current C-01 product contract and
resolved through the C-02 business-truth registry.  This module never declares
an owner, lifecycle, record, capability, or evidence truth of its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
import re
from typing import Any, Protocol

from ..apps.product_contract import AppProductContract
from ..core.business_truth import BusinessTruthError, BusinessTruthRegistry


class InstructionIssueCode(str, Enum):
    """Closed categories of Agent-visible authoring scaffolding."""

    APP_TUTORIAL = "app_tutorial"
    ARTIFICIAL_WAIT = "artificial_wait"
    BENCHMARK_DISCLOSURE = "benchmark_disclosure"
    OPERATION_SEQUENCE = "operation_sequence"
    TASK_TERMINATION = "task_termination"


@dataclass(frozen=True)
class InstructionIssue:
    """One deterministic source location rejected by the instruction lint."""

    code: InstructionIssueCode
    line: int
    column: int
    message: str
    excerpt: str

    def __post_init__(self) -> None:
        if not isinstance(self.code, InstructionIssueCode):
            raise TypeError("instruction issue code must be InstructionIssueCode")
        if type(self.line) is not int or self.line < 1:
            raise TypeError("instruction issue line must be a positive integer")
        if type(self.column) is not int or self.column < 1:
            raise TypeError("instruction issue column must be a positive integer")
        for label, value in (("message", self.message), ("excerpt", self.excerpt)):
            if type(value) is not str or not value or value != value.strip():
                raise TypeError(f"instruction issue {label} must be canonical text")

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "line": self.line,
            "column": self.column,
            "message": self.message,
            "excerpt": self.excerpt,
        }


class InstructionQualityError(ValueError):
    """An instruction is malformed or contains benchmark scaffolding."""

    def __init__(self, issues: tuple[InstructionIssue, ...]):
        if not isinstance(issues, tuple) or not issues:
            raise TypeError("InstructionQualityError requires a non-empty issue tuple")
        if not all(isinstance(issue, InstructionIssue) for issue in issues):
            raise TypeError("InstructionQualityError issues are invalid")
        self.issues = issues
        detail = "; ".join(
            f"{issue.code.value}@{issue.line}:{issue.column}: {issue.message}"
            for issue in issues
        )
        super().__init__(
            f"Agent-visible instruction violates authoring contract: {detail}"
        )


@dataclass(frozen=True)
class _InstructionRule:
    code: InstructionIssueCode
    pattern: re.Pattern[str]
    message: str


_INSTRUCTION_RULES = (
    _InstructionRule(
        InstructionIssueCode.APP_TUTORIAL,
        re.compile(
            r"应用菜单(?:和|与)?桌面中已安装"
            r"|(?:点击|点选|打开).{0,32}(?:按钮|菜单|页面|选项卡|字段)"
            r"|(?:按钮|菜单|页面|选项卡|字段).{0,32}(?:点击|点选|填写|输入)",
            re.IGNORECASE,
        ),
        "instruction must not teach an App menu or UI operation",
    ),
    _InstructionRule(
        InstructionIssueCode.ARTIFICIAL_WAIT,
        re.compile(
            r"`\s*(?:sleep|wait|advance|fast[- ]?forward)(?:\s|`)"
            r"|(?:终端|命令|terminal|shell|系统).{0,40}"
            r"(?:sleep|wait|advance|fast[- ]?forward)"
            r"|(?:sleep|wait|advance)\s+\d+(?:s|m|h|d)\b"
            r"|(?:wait|advance|fast[- ]?forward).{0,20}(?:tool|api|command)",
            re.IGNORECASE,
        ),
        "instruction must not teach waiting, time advance, or fast-forward commands",
    ),
    _InstructionRule(
        InstructionIssueCode.BENCHMARK_DISCLOSURE,
        re.compile(
            r"\b(?:benchmark|verifier|simulator|task[ -]?package|world[ -]?engine|"
            r"simulated[ -]?time|simulation[ -]?specific|reward[ -]?points?)\b"
            r"|(?:scor(?:e|ing)|评分|得分|总分).{0,18}"
            r"(?:condition|criterion|rule|weight|threshold|points?|"
            r"条件|标准|规则|权重|阈值|满分|扣分|奖励)"
            r"|(?:验证器|评测器|模拟器|仿真器|基准测试|任务包|世界引擎|明确终态)",
            re.IGNORECASE,
        ),
        "instruction exposes evaluation or simulation terminology",
    ),
    _InstructionRule(
        InstructionIssueCode.TASK_TERMINATION,
        re.compile(
            r"(?:不要|不得|一定不要|不能)\s*(?:提前)?(?:结束任务|结束本任务|停止任务)"
            r"|(?:完成.{0,28}后|只有.{0,100})(?:再|才|才能)结束(?:任务|本任务)?"
            r"|请重复(?:等待|检查|查看|核对|处理)"
            r"|(?:任务|工作)(?:完成|结束)(?:的)?(?:条件|标准)"
            r"|不要交付半成品",
            re.IGNORECASE,
        ),
        "instruction must state real outcomes instead of controlling task termination",
    ),
)


_SEQUENCE_RULES = (
    re.compile(
        r"(?:先|首先).{0,220}(?:再|然后|随后|之后|收到后|待.{0,40}后|最后)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:之后|随后).{0,180}(?:继续|再|然后|待.{0,40}后|直到)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:待|收到).{0,70}后.{0,180}(?:再|然后|继续|直到)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:创建|申请|上传|下单).{0,220}(?:送达|完成|收到|签收)后.{0,100}"
        r"(?:递交|提交|确认|继续)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"(?:按(?:照)?(?:以下|下列)步骤|依次(?:点击|打开|选择|填写|操作))"),
    re.compile(
        r"\b(?:first|firstly)\b.{0,220}\b(?:then|afterwards|finally)\b",
        re.IGNORECASE | re.DOTALL,
    ),
)

# A temporal dependency is part of the business, not an App tutorial.  In
# particular, payment permission, document review and physical handovers often
# require "first ... then ..." in an ordinary user's request.  Sequence words
# are an authoring violation only when the matched sequence also teaches a
# recognisable computer operation.  Product names alone are deliberately not
# treated as technical markers.
_COMPUTER_OPERATION = re.compile(
    r"(?:打开|进入|启动|切换到)[^\n。！？；;]{0,40}"
    r"(?:服务|软件|应用|客户端|网页|页面|菜单|选项卡|控制台|\bapp\b)"
    r"|(?:点击|点选|双击|勾选|填写|输入)[^\n。！？；;]{0,32}"
    r"(?:按钮|菜单|字段|控件|选项卡|对话框|表单)"
    r"|(?:调用|执行|运行)[^\n。！？；;]{0,40}"
    r"(?:API|接口|工具|命令|脚本|终端|CLI|shell|`|"
    r"[a-z_][a-z0-9_-]*(?:\.[a-z_][a-z0-9_-]*)+)"
    r"|\b(?:open|launch|navigate\s+to)\b[^\n.!?;]{0,40}"
    r"\b(?:app|application|client|page|menu|tab|console)\b"
    r"|\b(?:click|select|type\s+into|fill\s+in)\b[^\n.!?;]{0,32}"
    r"\b(?:button|menu|field|tab|dialog|form)\b"
    r"|\b(?:invoke|execute|run|call)\b[^\n!?;]{0,40}"
    r"(?:\b(?:API|tool|command|CLI|shell)\b|`|"
    r"[a-z_][a-z0-9_-]*(?:\.[a-z_][a-z0-9_-]*)+)",
    re.IGNORECASE,
)


def _computer_sequence_match(pattern: re.Pattern[str], paragraph: str):
    for candidate in pattern.finditer(paragraph):
        # The sequence pattern ends at "then"/"再". Include the following
        # action, but do not borrow a cue from an unrelated later sentence.
        following_action = re.split(
            r"[。！？；;\n]|[.!?](?:\s|$)",
            paragraph[candidate.end() : candidate.end() + 100],
            maxsplit=1,
        )[0]
        if _COMPUTER_OPERATION.search(candidate.group() + following_action):
            return candidate
    return None


def _source_location(text: str, offset: int) -> tuple[int, int, str]:
    line = text.count("\n", 0, offset) + 1
    line_start = text.rfind("\n", 0, offset) + 1
    line_end = text.find("\n", offset)
    if line_end < 0:
        line_end = len(text)
    column = offset - line_start + 1
    excerpt = text[line_start:line_end].strip()
    if len(excerpt) > 180:
        excerpt = excerpt[:177].rstrip() + "..."
    return line, column, excerpt


def _paragraph_spans(text: str) -> tuple[tuple[int, str], ...]:
    spans: list[tuple[int, str]] = []
    cursor = 0
    for match in re.finditer(r"(?:\r?\n){2,}", text):
        paragraph = text[cursor : match.start()]
        if paragraph.strip():
            spans.append((cursor, paragraph))
        cursor = match.end()
    paragraph = text[cursor:]
    if paragraph.strip():
        spans.append((cursor, paragraph))
    return tuple(spans)


def lint_instruction(text: str) -> tuple[InstructionIssue, ...]:
    """Return all structured authoring violations in deterministic order."""

    if type(text) is not str:
        raise TypeError("instruction must be a string")
    if not text or not text.strip():
        raise ValueError("instruction must be non-empty text")
    if "\x00" in text:
        raise ValueError("instruction must not contain NUL")

    issues: list[InstructionIssue] = []
    seen: set[tuple[InstructionIssueCode, int, int]] = set()

    def add(code: InstructionIssueCode, offset: int, message: str) -> None:
        line, column, excerpt = _source_location(text, offset)
        key = (code, line, column)
        if key in seen:
            return
        seen.add(key)
        issues.append(InstructionIssue(code, line, column, message, excerpt))

    for rule in _INSTRUCTION_RULES:
        for match in rule.pattern.finditer(text):
            add(rule.code, match.start(), rule.message)

    for paragraph_offset, paragraph in _paragraph_spans(text):
        for pattern in _SEQUENCE_RULES:
            match = _computer_sequence_match(pattern, paragraph)
            if match is not None:
                add(
                    InstructionIssueCode.OPERATION_SEQUENCE,
                    paragraph_offset + match.start(),
                    "instruction prescribes a computer operation sequence instead of a real goal",
                )
                break

    return tuple(
        sorted(issues, key=lambda issue: (issue.line, issue.column, issue.code.value))
    )


def validate_instruction(text: str) -> None:
    """Fail closed when an Agent-visible instruction contains scaffolding."""

    issues = lint_instruction(text)
    if issues:
        raise InstructionQualityError(issues)


class _ProductPackage(Protocol):
    app_id: str
    product_contract: AppProductContract


class ProductDiscoverabilityCode(str, Enum):
    """Closed failures for the baseline App-surface discoverability gate."""

    INTERNAL_COPY = "internal_copy"
    MISSING_ORIENTATION = "missing_orientation"
    MISSING_RECOVERY = "missing_recovery"
    MISSING_STATE_CLUE = "missing_state_clue"
    TRUTH_REFERENCE = "truth_reference"


@dataclass(frozen=True)
class ProductDiscoverabilityIssue:
    code: ProductDiscoverabilityCode
    app_id: str
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.code, ProductDiscoverabilityCode):
            raise TypeError("discoverability issue code is invalid")
        for label, value in (("app_id", self.app_id), ("message", self.message)):
            if type(value) is not str or not value or value != value.strip():
                raise TypeError(f"discoverability issue {label} must be canonical text")

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code.value,
            "app_id": self.app_id,
            "message": self.message,
        }


class ProductDiscoverabilityError(ValueError):
    def __init__(self, issues: tuple[ProductDiscoverabilityIssue, ...]):
        if not isinstance(issues, tuple) or not issues:
            raise TypeError("ProductDiscoverabilityError requires issues")
        if not all(isinstance(issue, ProductDiscoverabilityIssue) for issue in issues):
            raise TypeError("ProductDiscoverabilityError issues are invalid")
        self.issues = issues
        detail = "; ".join(
            f"{issue.app_id}:{issue.code.value}: {issue.message}" for issue in issues
        )
        super().__init__(f"App product discoverability contract failed: {detail}")


_PLACEHOLDER_COPY = re.compile(
    r"\b(?:todo|tbd|n/?a|not implemented)\b|(?:待补充|待实现|暂未实现|占位)",
    re.IGNORECASE,
)


def product_discoverability_issues(
    packages: tuple[_ProductPackage, ...],
    business_truth: BusinessTruthRegistry,
) -> tuple[ProductDiscoverabilityIssue, ...]:
    """Resolve C-01 surface clues against C-02 without declaring new truth."""

    if not isinstance(packages, tuple):
        raise TypeError("product packages must be a tuple")
    if not isinstance(business_truth, BusinessTruthRegistry):
        raise TypeError("business_truth must be BusinessTruthRegistry")
    if not packages:
        raise ValueError("product packages must not be empty")
    package_rows: list[tuple[str, AppProductContract, _ProductPackage]] = []
    for index, package in enumerate(packages):
        app_id = getattr(package, "app_id", None)
        if type(app_id) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]*", app_id):
            raise TypeError(
                f"product packages[{index}].app_id must be a canonical identifier"
            )
        contract = getattr(package, "product_contract", None)
        if not isinstance(contract, AppProductContract):
            raise TypeError(f"{app_id} product_contract is invalid")
        package_rows.append((app_id, contract, package))
    app_ids = tuple(row[0] for row in package_rows)
    if len(app_ids) != len(set(app_ids)):
        raise ValueError("product package app_ids must be unique")

    issues: list[ProductDiscoverabilityIssue] = []
    for _app_id, contract, package in sorted(package_rows):
        navigation = dict(contract.navigation)
        entry_label = (
            navigation[contract.entry_screen]
            if contract.entry_screen in navigation
            else None
        )
        if entry_label is None or _PLACEHOLDER_COPY.search(entry_label):
            issues.append(
                ProductDiscoverabilityIssue(
                    ProductDiscoverabilityCode.MISSING_ORIENTATION,
                    package.app_id,
                    "entry screen has no user-facing navigation clue",
                )
            )
        journey = dict(contract.journey)
        exemptions = dict(contract.phase_exemptions)
        if not (journey["discovery"] or journey["detail"]) and not (
            exemptions.get("discovery") and exemptions.get("detail")
        ):
            issues.append(
                ProductDiscoverabilityIssue(
                    ProductDiscoverabilityCode.MISSING_ORIENTATION,
                    package.app_id,
                    "product has neither a discovery/detail path nor explicit rationale",
                )
            )
        if not (journey["status"] or journey["notification"]) and not (
            exemptions.get("status") and exemptions.get("notification")
        ):
            issues.append(
                ProductDiscoverabilityIssue(
                    ProductDiscoverabilityCode.MISSING_STATE_CLUE,
                    package.app_id,
                    "product has neither a state/notification path nor explicit rationale",
                )
            )
        if len(contract.error_recovery) < 12:
            issues.append(
                ProductDiscoverabilityIssue(
                    ProductDiscoverabilityCode.MISSING_RECOVERY,
                    package.app_id,
                    "error recovery copy is not actionable",
                )
            )
        visible_copy = (
            contract.mental_model,
            contract.notification,
            contract.error_recovery,
            *navigation.values(),
        )
        if any(_PLACEHOLDER_COPY.search(value) for value in visible_copy):
            issues.append(
                ProductDiscoverabilityIssue(
                    ProductDiscoverabilityCode.INTERNAL_COPY,
                    package.app_id,
                    "product surface contains placeholder or implementation copy",
                )
            )
        try:
            business_truth.validate_presentations(
                package.app_id, contract.presentation_bindings
            )
        except BusinessTruthError as exc:
            issues.append(
                ProductDiscoverabilityIssue(
                    ProductDiscoverabilityCode.TRUTH_REFERENCE,
                    package.app_id,
                    str(exc),
                )
            )
    return tuple(sorted(issues, key=lambda issue: (issue.app_id, issue.code.value)))


def validate_product_discoverability(
    packages: tuple[_ProductPackage, ...],
    business_truth: BusinessTruthRegistry,
) -> None:
    issues = product_discoverability_issues(packages, business_truth)
    if issues:
        raise ProductDiscoverabilityError(issues)


@lru_cache(maxsize=1)
def _current_business_truth_registry() -> BusinessTruthRegistry:
    """Assemble C-02 through the real canonical System registration path once."""

    from ..assembly import register_canonical_systems
    from ..core.world import World

    world = World(seed=0)
    register_canonical_systems(world)
    return world.business_truth


def current_product_discoverability_issues(
    packages: tuple[_ProductPackage, ...],
) -> tuple[ProductDiscoverabilityIssue, ...]:
    """Quality-report view over the same compiler C-01/C-02 registry."""

    return product_discoverability_issues(packages, _current_business_truth_registry())


def validate_current_product_discoverability(
    packages: tuple[_ProductPackage, ...],
) -> None:
    """Compiler gate against the current C-01/C-02 contracts."""

    issues = current_product_discoverability_issues(packages)
    if issues:
        raise ProductDiscoverabilityError(issues)


# Communication record types that pin one channel. A rubric gate on one of
# them is only legitimate when the user's instruction asks for that channel;
# otherwise an equivalent written reply from the same party is wrongly zeroed.
_CHANNEL_RECORDS = {
    "call_utterances": "phone",
    "calls": "phone",
    "voicemails": "phone",
    "emails": "email",
}
_CHANNEL_WORDS = {
    "phone": re.compile(r"电话|致电|打给|来电|通话|语音|call|phone", re.I),
    "email": re.compile(r"邮件|邮箱|e-?mail", re.I),
}


@dataclass(frozen=True)
class EvaluationIssue:
    """One deterministic evaluation-authoring problem."""

    code: str
    item: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "item": self.item, "message": self.message}


def _expression_truths(expression: Any) -> set[str]:
    if not isinstance(expression, dict):
        return set()
    if set(expression) == {"truth"}:
        return {str(expression["truth"])}
    return {
        ref for argument in expression.get("args") or [] for ref in _expression_truths(argument)
    }


def _mandatory_truths(expression: Any) -> set[str]:
    """Truth refs required on every successful branch of an expression."""
    if not isinstance(expression, dict):
        return set()
    if set(expression) == {"truth"}:
        return {str(expression["truth"])}
    operation = expression.get("op")
    arguments = expression.get("args") or []
    if operation == "and":
        return {
            ref
            for argument in arguments
            for ref in _mandatory_truths(argument)
        }
    if operation == "or" and arguments:
        return set.intersection(*[_mandatory_truths(argument) for argument in arguments])
    if operation == "not":
        return set()
    return _expression_truths(expression)


def evaluation_issues(instruction: str, evaluation: dict[str, Any]) -> tuple[EvaluationIssue, ...]:
    """Flag scoring gates that are not grounded in the user's request.

    - ``unrequested_channel``: a binary item depends on a single-channel
      record (e.g. phone utterances) while the instruction never asks for
      that channel.
    - ``fixed_delivery_path``: an absent deliverable is read only at its
      declared path. Advisory: correct when the instruction names that
      location; otherwise declare ``target_required: false``.
    """

    truths = {row.get("id"): row for row in evaluation.get("truths") or []}
    issues: list[EvaluationIssue] = []
    for component in evaluation.get("components") or []:
        for item in component.get("items") or []:
            if item.get("method") != "binary":
                continue
            refs = _mandatory_truths(item.get("condition")) | _mandatory_truths(item.get("when"))
            for ref in sorted(refs):
                record = (truths.get(ref) or {}).get("record") or {}
                channel = _CHANNEL_RECORDS.get((record.get("source") or {}).get("record_type", ""))
                if channel and not _CHANNEL_WORDS[channel].search(instruction):
                    issues.append(
                        EvaluationIssue(
                            "unrequested_channel",
                            f"{component.get('id')}.{item.get('id')}",
                            f"binary gate {ref!r} requires the {channel} channel, "
                            "which the instruction does not ask for; accept any "
                            "attributable reply from the responsible party",
                        )
                    )
    for artifact in evaluation.get("artifacts") or []:
        if (
            "candidates" not in artifact
            and artifact.get("initial_state") == "absent"
            and artifact.get("target_required", True)
        ):
            issues.append(
                EvaluationIssue(
                    "fixed_delivery_path",
                    str(artifact.get("id")),
                    "deliverable has a fixed path; declare target_required false when the instruction names no location",
                )
            )
    return tuple(issues)
