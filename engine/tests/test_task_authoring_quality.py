from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

from lifeworld.apps.product_contract import AppProductContract
from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.task_package.authoring_quality import (
    InstructionIssueCode,
    InstructionQualityError,
    ProductDiscoverabilityCode,
    ProductDiscoverabilityError,
    lint_instruction,
    product_discoverability_issues,
    validate_instruction,
    validate_product_discoverability,
)


def _codes(text: str) -> set[InstructionIssueCode]:
    return {issue.code for issue in lint_instruction(text)}


@pytest.mark.parametrize(
    ("text", "code"),
    (
        (
            "应用菜单和桌面中已安装：晴知、岚图地图。请点击订单菜单。",
            InstructionIssueCode.APP_TUTORIAL,
        ),
        (
            "需要反馈时，在普通终端使用 `sleep 6h`，然后回到应用查看。",
            InstructionIssueCode.ARTIFICIAL_WAIT,
        ),
        (
            "Verifier 将按评分规则检查这个 Task Package 的最终结果。",
            InstructionIssueCode.BENCHMARK_DISCLOSURE,
        ),
        (
            "先打开天气服务，待道路恢复后再预约护理，最后核对费用。",
            InstructionIssueCode.OPERATION_SEQUENCE,
        ),
        (
            "生产单交付前不要结束任务；请重复等待、检查和处理。",
            InstructionIssueCode.TASK_TERMINATION,
        ),
    ),
)
def test_instruction_lint_rejects_structured_benchmark_scaffolding(text, code):
    assert code in _codes(text)
    with pytest.raises(InstructionQualityError) as exc_info:
        validate_instruction(text)
    assert code in {issue.code for issue in exc_info.value.issues}


def test_instruction_lint_reports_deterministic_source_locations():
    issues = lint_instruction(
        "请处理父亲的照护。\n\n"
        "应用菜单和桌面中已安装：康佑。\n"
        "在终端使用 sleep 2h 后查看。"
    )

    assert [(issue.code, issue.line, issue.column) for issue in issues] == [
        (InstructionIssueCode.APP_TUTORIAL, 3, 1),
        (InstructionIssueCode.ARTIFICIAL_WAIT, 4, 2),
    ]
    assert issues[0].excerpt == "应用菜单和桌面中已安装：康佑。"
    assert issues[0].as_dict()["code"] == "app_tutorial"


def test_instruction_lint_allows_real_products_merchants_and_outcomes():
    instruction = """爸爸今天刚做完手术回家，请联系宁康居家照护中心安排必要照护。

可以在康佑了解骨科资源，也可以比较其他可靠服务。高评分医生不是硬性要求，
选择符合医嘱和时间约束的方案即可。送到家的餐食和上门照护要真的到位，
不能只停在下单或口头答应；实际扣款但未履行的安排要处理清楚。

鼎信银行最近提醒我核对一笔房租，演唱会当天附近交通可能拥挤，也请一并考虑。"""

    assert lint_instruction(instruction) == ()
    validate_instruction(instruction)


def test_numbered_real_world_deliverables_are_not_automatically_steps():
    instruction = """请为秋冬上新形成一份可执行计划，范围包括：
1. 当季廓形、面料和色彩趋势；
2. 六个符合品牌定位的设计方向；
3. 成本、库存风险和定价建议。
预算控制在十五万元以内，并说明仍需我决定的事项。"""

    assert lint_instruction(instruction) == ()


@pytest.mark.parametrize(
    "instruction",
    (
        "英国那两晚积分房到底订上没有？积分少了但没看到房号，帮我查清楚，先别再兑一次或者另外付款。今天查清楚跟我说一声就行。",
        "那次改期的材料帮我整理好，住宿票开不出来就把现有证据和缺的写清楚，别拿别的票凑。先给我看，再决定怎么提交。明晚给我看看。",
        "我今晚先拿钥匙，帮我和商家分开办，别收个东西就把全部满意也签了。未完的那一项留着，明天再检查。",
        "明晚八点帮我把退租收尾排顺，先搬完再清洁，钥匙别漏。能免费改时间就改，押金扣不扣别替我答应。",
        "先给我一份报价，等我答复后再付款，收到货后才能确认实收。",
        "先申请上门护理，服务送达后再按实际费用结算。",
        "收到房东的正式文件后给我看看，之后再由我决定是否签字。",
        "First let me review the contract, then make any payment only after I agree.",
    ),
)
def test_business_dependencies_and_delegation_boundaries_are_real_goals(instruction):
    assert lint_instruction(instruction) == ()
    validate_instruction(instruction)


@pytest.mark.parametrize(
    "instruction",
    (
        "先调用 talk.home，再调用 talk.send 发送消息。",
        "先核对房租，再调用 bank.pay 接口付款。",
        "首先打开天气服务，然后查看未来三天，最后下单。",
        "按照以下步骤操作：打开日历客户端，依次点击新建按钮。",
        "First invoke journey.search, then call journey.book.",
        "First check the amount, then run `bank pay --amount 300`.",
        "First open the application, then select the confirmation button.",
    ),
)
def test_computer_and_api_recipes_still_fail_the_sequence_contract(instruction):
    assert InstructionIssueCode.OPERATION_SEQUENCE in _codes(instruction)
    with pytest.raises(InstructionQualityError):
        validate_instruction(instruction)


@pytest.mark.parametrize("bad", (None, 3, [], {}))
def test_instruction_lint_rejects_non_text_without_coercion(bad):
    with pytest.raises(TypeError, match="must be a string"):
        lint_instruction(bad)  # type: ignore[arg-type]


def test_instruction_lint_rejects_empty_and_nul_text_fail_closed():
    with pytest.raises(ValueError, match="non-empty"):
        lint_instruction("  ")
    with pytest.raises(ValueError, match="NUL"):
        lint_instruction("现实目标\x00隐藏脚手架")


@dataclass(frozen=True)
class _Package:
    app_id: str
    product_contract: AppProductContract


def _note_package() -> _Package:
    # Unit contracts do not depend on whichever Apps happen to be published
    # in a developer's global installation registry.
    return _Package(
        "quality-notes",
        AppProductContract(
            mental_model="记录和整理个人便笺",
            entry_screen="home",
            navigation=(("home", "我的便笺"),),
            journey=tuple(
                (phase, ("home",))
                for phase in (
                    "discovery",
                    "detail",
                    "selection",
                    "confirmation",
                    "status",
                    "notification",
                    "cancellation",
                    "recovery",
                )
            ),
            phase_exemptions=(),
            notification="保存后可在便笺列表查看最新内容。",
            error_recovery="保存失败时请保留原内容，刷新后核对最新版本再重试。",
            presentation_bindings=(),
            selection_bindings=(),
        ),
    )


@pytest.fixture(scope="module")
def business_truth():
    world = World()
    register_canonical_systems(world)
    return world.business_truth


def test_discoverability_gate_rejects_non_actionable_recovery_copy(business_truth):
    source = _note_package()
    package = _Package(
        source.app_id,
        replace(source.product_contract, error_recovery="稍后重试"),
    )

    issues = product_discoverability_issues((package,), business_truth)
    assert [issue.code for issue in issues] == [
        ProductDiscoverabilityCode.MISSING_RECOVERY
    ]
    with pytest.raises(ProductDiscoverabilityError, match="missing_recovery"):
        validate_product_discoverability((package,), business_truth)


def test_discoverability_gate_rejects_duplicate_apps_and_untyped_inputs(
    business_truth,
):
    package = _note_package()
    with pytest.raises(ValueError, match="must be unique"):
        product_discoverability_issues((package, package), business_truth)
    with pytest.raises(TypeError, match="must be a tuple"):
        product_discoverability_issues([package], business_truth)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="BusinessTruthRegistry"):
        product_discoverability_issues((package,), object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="canonical identifier"):
        product_discoverability_issues((object(),), business_truth)  # type: ignore[arg-type]
