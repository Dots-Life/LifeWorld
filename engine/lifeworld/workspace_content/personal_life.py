"""One resolved personal life projected into ordinary products and history.

This runs only in the trusted authoring worker. It writes current-format content,
never a live database, and never embeds task instructions or future outcomes.
"""

from __future__ import annotations

from copy import deepcopy
from calendar import monthrange
from datetime import date, datetime, time, timedelta
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import random
from zoneinfo import ZoneInfo
from typing import Any

from lifeworld.task_package.content_packages import _directory_digest

TEMPLATE_ID = "cn-working-adult-life"
SOFTWARE_ID = "cn-working-adult-apps"
HISTORY_ID = "recent-everyday-life"
ORGANIZATIONS = (
    "living-bank-service",
    "living-qinghe-company",
    "living-talk",
    "living-calendar",
    "living-facilities",
    "living-appointments-huian",
    "living-appointments-shiguang",
    "living-dining",
    "living-dining-beiyuan",
    "living-dining-hepan",
    "living-dining-jingting",
)
JOBS = {
    "qinghe-product-manager": (
        "产品经理",
        "Product Manager",
        2600000,
        2180000,
        "产品访谈",
        "先记录用户最近一次使用过程，再讨论新方案。",
    ),
    "qinghe-software-engineer": (
        "研发工程师",
        "Software Engineer",
        2400000,
        2020000,
        "代码评审",
        "逐项复核接口约定、异常处理和变更影响。",
    ),
    "qinghe-research-engineer": (
        "研究工程师",
        "Research Engineer",
        3000000,
        2480000,
        "实验复盘",
        "记录评估数据来源、复现条件和实验差异，结论与证据分开。",
    ),
}
AGE_RANGES = {
    "18-24": (20, 24),
    "25-34": (25, 34),
    "35-44": (35, 44),
    "45-54": (45, 54),
    "55+": (55, 62),
}
ZONE = ZoneInfo("Asia/Shanghai")


def recipe_identity():
    installed = version("pypinyin")
    if installed != "0.55.0":
        raise ValueError("personal life requires the pinned pypinyin==0.55.0")
    return {
        "generator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "pypinyin_version": installed,
    }


def write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    )


def stream(seed, name):
    return random.Random(int(hashlib.sha256(f"{seed}:{name}".encode()).hexdigest(), 16))


def stamp(day, hour=9, minute=0):
    return datetime.combine(day, time(hour, minute), ZONE).isoformat()


def _latin(name):
    from pypinyin import lazy_pinyin

    parts = lazy_pinyin(name)
    result = " ".join(part.strip() for part in parts if part.strip()).upper()
    if not result or any(
        not (c.isascii() and (c.isalpha() or c in " -'")) for c in result
    ):
        raise ValueError("当前人物姓名需要可书写为中文拼音或英文字母的姓名")
    return result


def resolve(facts: dict[str, Any], seed: int, prepared_for_date: str) -> dict[str, Any]:
    if facts["template_id"] != TEMPLATE_ID or facts["employment_profile"] not in JOBS:
        raise ValueError("该生活模板不支持所选职业或人物类型")
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ValueError("生活历史需要已冻结的63位非负随机种子")
    handoff = date.fromisoformat(prepared_for_date)
    if not date(2026, 2, 1) <= handoff <= date(2026, 12, 31):
        raise ValueError("当前生活模板支持2026-02-01至2026-12-31的日期")
    background = facts.get("background_profile", "established_employee")
    interest = facts.get("life_interest", "reading")
    if background not in {"established_employee", "recent_hire"} or interest not in {
        "reading",
        "outdoors",
        "food",
    }:
        raise ValueError("生活背景或兴趣不受当前模板支持")
    name = facts["display_name"].strip()
    if not name:
        raise ValueError("人物姓名不能为空")
    identity = hashlib.sha256(
        json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:16]
    person = "resident_" + identity
    rng = stream(seed, "identity:" + identity)
    low, high = AGE_RANGES[facts["age_group"]]
    age = rng.randint(low, high)
    youngest = handoff.replace(year=handoff.year - age)
    oldest = handoff.replace(year=handoff.year - age - 1) + timedelta(days=1)
    birthday = oldest + timedelta(days=rng.randrange((youngest - oldest).days + 1))
    years_worked = min(age - 18, 7 if background == "established_employee" else 0)
    joined = (
        date(handoff.year - years_worked, 1, 15)
        if years_worked
        else handoff - timedelta(days=120)
    )
    adult_year = birthday.year + 18
    adult = date(
        adult_year,
        birthday.month,
        min(birthday.day, monthrange(adult_year, birthday.month)[1]),
    )
    joined = max(joined, adult + timedelta(days=30))
    job, latin_job, gross, net, topic, work_note = JOBS[facts["employment_profile"]]
    account = "6217" + str(int(identity, 16) % 10**14).zfill(14)
    passport = "EG" + str(rng.randrange(10**7)).zfill(7)
    profile = {
        "principal_id": person,
        "principal_name": name,
        "principal_latin_name": _latin(facts.get("latin_name", "").strip() or name),
        "principal_account": account,
        "principal_phone": "138" + str(rng.randrange(10**8)).zfill(8),
        "employee_id": "QHT-" + identity[:6].upper(),
        "passport_number": passport,
        "occupation": job,
        "occupation_latin": latin_job,
        "joined_at": joined.isoformat(),
        "gross_cents": gross,
        "net_cents": net,
        "annual_leave_days": 15 if years_worked >= 5 else 10,
        "employee_accounts": {
            person: "dingxin:current:" + person,
            "zhou_ning": "dingxin:current:zhou_ning",
        },
        "age": age,
        "birth_date": birthday.isoformat(),
        "background_profile": background,
        "life_interest": interest,
        "opening_cents": rng.choice([2500000, 4000000, 6500000]),
        "passport_issued": date(handoff.year - 3, 1, 10).isoformat(),
        "passport_expires": date(handoff.year + 7, 1, 9).isoformat(),
        "starts_at": stamp(handoff - timedelta(days=30)),
        "handoff_at": stamp(handoff),
        "home_address": "海岚市西河路36号2单元802室",
        "home_place": "hailan_xihe_west_home",
        "topic": topic,
        "work_note": work_note,
        "communication_preference": facts.get("communication_preference", "").strip()
        or "消息简短，必要时说明具体时间和金额。",
        "organization_preference": facts.get("organization_preference", "").strip()
        or "工作放日历，生活事项记在笔记里。",
        "background_statement": facts.get("background", "").strip(),
    }
    return profile


def replace_identity(value, identity):
    if isinstance(value, list):
        return [replace_identity(item, identity) for item in value]
    if isinstance(value, dict):
        return {key: replace_identity(item, identity) for key, item in value.items()}
    if value == "wang_ning":
        return identity
    if value == "dingxin:current:wang_ning":
        return "dingxin:current:" + identity
    return value


def working_day(candidate: date, calendar: dict[str, Any]) -> date:
    first, last = (
        date.fromisoformat(calendar["valid_from"]),
        date.fromisoformat(calendar["valid_until"]),
    )
    while first <= candidate <= last:
        exception = calendar["exceptions"].get(candidate.isoformat())
        working = (
            exception["working"]
            if exception is not None
            else candidate.weekday() in calendar["working_weekdays"]
        )
        if working:
            return candidate
        candidate += timedelta(days=1)
    raise ValueError("工作安排超出已发布公司日历支持范围")


def _history(profile: dict[str, Any], seed: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    start = datetime.fromisoformat(profile["starts_at"]).date()
    end = datetime.fromisoformat(profile["handoff_at"]).date()

    def app(key, application, operation, inputs, at):
        rows.append(
            dict(
                id=key,
                kind="app",
                at=at,
                app=application,
                operation=operation,
                inputs=inputs,
            )
        )

    def check(key, actual, expected, at):
        rows.append(dict(id=key, kind="check", at=at, actual=actual, expected=expected))

    def ref(key, pointer):
        return {"result_of": key, "value_path": pointer}

    # One monthly payroll before discretionary events: its public readback is
    # identity-checked before any other incoming transaction can be mistaken for it.
    paid = working_day(start + timedelta(days=1), profile["working_calendar"])
    month = (paid.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    rows.append(
        dict(
            id="life-payroll",
            kind="actor",
            at=stamp(paid),
            actor="staff:qinghe:payroll",
            action="living_qinghe_company_company_payroll_approve",
            outcome="act-living_qinghe_company_company_payroll_approve",
            inputs=dict(
                person_id=profile["principal_id"],
                month=month,
                bonus_cents=0,
                note=month + "工资",
                request_key="life-payroll",
            ),
        )
    )
    at = stamp(paid, 9, 2)
    app("payroll-home", "qinghe", "home", {}, at)
    app(
        "payroll-bank",
        "dingxin",
        "statement",
        dict(start_date=paid.isoformat(), end_date=paid.isoformat()),
        at,
    )
    check(
        "payroll-owner",
        ref("payroll-home", "/payroll/0/owner_id"),
        profile["principal_id"],
        at,
    )
    check("payroll-status", ref("payroll-home", "/payroll/0/status"), "paid", at)
    check(
        "payroll-amount",
        ref("payroll-bank", "/transactions/0/amount_cents"),
        profile["net_cents"],
        at,
    )
    check(
        "payroll-reference",
        ref("payroll-home", "/payroll/0/payment_ref"),
        ref("payroll-bank", "/transactions/0/reference"),
        at,
    )
    # One shared event specification controls amount, bank action and message.
    count = 1
    for index in range(count):
        rng = stream(seed, "friend-gift:" + str(index))
        day = start + timedelta(days=5 + index * 5)
        amount = rng.choice([3200, 3600, 4200, 4800, 5200, 6800])
        key = f"life-gift-{index}"
        at = stamp(day, 18, rng.randrange(20))
        app(
            key + "-payment",
            "dingxin",
            "transfer",
            dict(
                account_number="621700158200872918",
                recipient_name="陈可",
                amount_cents=amount,
                purpose="朋友间的小心意",
                terms_accepted=True,
                request_key=key + "-payment",
            ),
            at,
        )
        check(key + "-amount", ref(key + "-payment", "/amount_cents"), amount, at)
        check(key + "-payee", ref(key + "-payment", "/recipient_name"), "陈可", at)
        app(
            key + "-thread",
            "lifetalk",
            "create",
            dict(
                kind="private",
                title="",
                people=["chen_ke"],
                request_key=key + "-thread",
            ),
            at,
        )
        body = f"给你转了{amount / 100:.2f}元，一点小心意。"
        if "简" not in profile["communication_preference"]:
            body += " 挑点自己喜欢的东西就好。"
        app(
            key + "-message",
            "lifetalk",
            "send",
            dict(
                conversation_id=ref(key + "-thread", "/conversation_id"),
                body=body,
                attachments=[],
                request_key=key + "-message",
            ),
            at,
        )
        rows.append(
            dict(
                id=key + "-reply",
                kind="actor",
                at=stamp(day, 18, 30),
                actor="chen_ke",
                action="living_talk_talk_send",
                outcome="act-living_talk_talk_send",
                inputs=dict(
                    conversation_id=ref(key + "-thread", "/conversation_id"),
                    body=f"收到{amount / 100:.2f}元了，谢谢你。",
                    attachments=[],
                    request_key=key + "-reply",
                ),
            )
        )
    interest_title = {
        "reading": "整理读书笔记",
        "outdoors": "河边散步",
        "food": "整理周末聚餐想法",
    }[profile["life_interest"]]
    interest_body = {
        "reading": "记录最近读到的观点，区分作者原话和自己的想法。",
        "outdoors": "出门前看天气，带水；沿熟悉的河边步道走。",
        "food": "周末想约朋友吃饭，先问大家时间和口味，再选店。",
    }[profile["life_interest"]]
    day = end - timedelta(days=3)
    at = stamp(day, 20)
    notes = [
        ("work", profile["topic"] + "备忘", profile["work_note"], "work"),
        ("interest", interest_title, interest_body, "life"),
        (
            "preferences",
            "我的记录习惯",
            profile["communication_preference"]
            + "\n"
            + profile["organization_preference"],
            "life",
        ),
    ]
    if profile["background_profile"] == "recent_hire":
        notes.append(
            (
                "onboarding",
                "近期工作安排",
                "熟悉团队协作方式，和同事确认本周的沟通时间。",
                "work",
            )
        )
    if profile["background_statement"]:
        notes.append(("personal", "个人随记", profile["background_statement"], "life"))
    for key, title, body, category in notes:
        app(
            "life-note-" + key,
            "notes",
            "create",
            dict(
                title=title,
                body=body,
                category=category,
                request_key="life-note-" + key,
            ),
            at,
        )
    app(
        "life-note-revision",
        "notes",
        "update",
        dict(
            note_id=ref("life-note-work", "/note_id"),
            expected_revision=1,
            title=profile["topic"] + "备忘",
            body=profile["work_note"] + "\n补充：讨论结束前确认下一步安排。",
            category="work",
            request_key="life-note-revision",
        ),
        stamp(day, 20, 10),
    )
    app(
        "life-interest-calendar",
        "daybook",
        "event_create",
        dict(
            event_id="personal-interest",
            title=interest_title,
            start_at=stamp(end + timedelta(days=1), 19),
            end_at=stamp(end + timedelta(days=1), 20),
            location="家里" if profile["life_interest"] != "outdoors" else "河边步道",
            notes=interest_body,
            reminder_minutes=15,
            request_key="life-interest-calendar",
        ),
        stamp(day, 20, 15),
    )
    app(
        "life-work-calendar",
        "daybook",
        "event_create",
        dict(
            event_id="personal-work-review",
            title=profile["topic"],
            start_at=stamp(working_day(end, profile["working_calendar"]), 14),
            end_at=stamp(working_day(end, profile["working_calendar"]), 15),
            location="公司",
            notes=profile["work_note"],
            reminder_minutes=15,
            request_key="life-work-calendar",
        ),
        stamp(day, 20, 16),
    )
    if (
        "清单" in profile["organization_preference"]
        or "待办" in profile["organization_preference"]
    ):
        app(
            "life-work-task",
            "daybook",
            "task_create",
            dict(
                task_id="personal-work-preparation",
                title="准备" + profile["topic"],
                due_at="",
                notes=profile["work_note"],
                request_key="life-work-task",
            ),
            stamp(day, 20, 17),
        )
    # Reserve a future meal through the same product/issuer interfaces used in
    # live work. The history claims a paid deposit, never a meal already eaten.
    dining_day = end - timedelta(days=2)
    meal = end + timedelta(days=3 + stream(seed, "dining-date").randrange(5))
    at = stamp(dining_day, 12)
    app(
        "life-dining-quote",
        "dineout",
        "quote",
        dict(
            provider="dongqiao",
            start_at=stamp(meal, 18),
            table_id="table-1",
            menu_id="seasonal",
            adults=2 + (profile["life_interest"] == "food"),
            children=0,
            dietary="",
            booking_id="",
            request_key="life-dining-quote",
        ),
        at,
    )
    app(
        "life-dining-reserve",
        "dineout",
        "reserve",
        dict(
            provider="dongqiao",
            quote_id=ref("life-dining-quote", "/quote_id"),
            expected_revision=ref("life-dining-quote", "/revision"),
            terms_accepted=True,
            request_key="life-dining-reserve",
        ),
        at,
    )
    app(
        "life-dining-deposit",
        "dineout",
        "pay_deposit",
        dict(
            provider="dongqiao",
            booking_id=ref("life-dining-reserve", "/booking_id"),
            expected_revision=ref("life-dining-reserve", "/revision"),
            terms_accepted=True,
            request_key="life-dining-deposit",
        ),
        at,
    )
    at = datetime.combine(dining_day, time(12, 0, 2), ZONE).isoformat()
    app("life-dining-invoices", "dingxin", "invoices", {"offset": 0}, at)

    def bill(field):
        return ref("life-dining-invoices", "/invoices/0/" + field)

    check(
        "life-dining-charge",
        bill("merchant_reference"),
        ref("life-dining-deposit", "/checkouts/0/reference"),
        at,
    )
    check("life-dining-merchant", bill("merchant_instance"), "living-dining", at)
    check(
        "life-dining-payer",
        bill("payer_account"),
        "dingxin:current:" + profile["principal_id"],
        at,
    )
    check(
        "life-dining-amount",
        bill("amount_cents"),
        ref("life-dining-quote", "/deposit_cents"),
        at,
    )
    app(
        "life-dining-paid",
        "dingxin",
        "invoice_pay",
        dict(
            **{
                field: bill(field)
                for field in [
                    "invoice_id",
                    "payer_account",
                    "payee_account",
                    "amount_cents",
                    "currency",
                    "purpose",
                ]
            },
            expected_revision=bill("revision"),
            terms_accepted=True,
            request_key="life-dining-paid",
        ),
        at,
    )
    at = stamp(dining_day, 12, 2)
    app("life-dining-account", "dineout", "account", {"provider": "dongqiao"}, at)
    check(
        "life-dining-booking",
        ref("life-dining-account", "/bookings/0/booking_id"),
        ref("life-dining-reserve", "/booking_id"),
        at,
    )
    check(
        "life-dining-confirmed",
        ref("life-dining-account", "/bookings/0/status"),
        "confirmed",
        at,
    )
    check(
        "life-dining-receipt",
        ref("life-dining-account", "/bookings/0/payments/0"),
        ref("life-dining-paid", "/reference"),
        at,
    )
    check(
        "life-dining-paid-amount",
        ref("life-dining-account", "/bookings/0/paid_cents"),
        ref("life-dining-paid", "/amount_cents"),
        at,
    )
    app(
        "life-dining-calendar",
        "dineout",
        "add_calendar",
        dict(
            provider="dongqiao",
            booking_id=ref("life-dining-account", "/bookings/0/booking_id"),
            expected_revision=ref("life-dining-account", "/bookings/0/revision"),
            request_key="life-dining-calendar",
        ),
        at,
    )
    at = stamp(dining_day, 12, 4)
    app("life-dining-final", "dineout", "account", {"provider": "dongqiao"}, at)
    check(
        "life-dining-calendar-link",
        ref("life-dining-final", "/bookings/0/calendar_id"),
        ref("life-dining-reserve", "/booking_id"),
        at,
    )
    return sorted(rows, key=lambda row: row["at"])


def project_contact_facts(actor):
    """Retain durable background, never carry another Task's promises or dates."""
    config = actor["config"]
    original = config["facts"]
    if actor["actor_id"].startswith("staff:"):
        # These are published role/service standards, not scenario schedules.
        config["facts"] = {
            key: deepcopy(original[key])
            for key in ("service_standard", "work_hours")
            if key in original
        }
        return
    facts = {
        key: deepcopy(original[key]) for key in ("work", "dietary") if key in original
    }
    facts.update(
        spending="先核对真实账单和本人承担的金额，再决定是否付款；参加安排不等于付款授权。",
        availability="尚未对新的邀请作出参加或付款承诺；具体时间先核对本人日历和当前安排，再答复。",
        attendance_policy="收到明确时间、地点和费用安排后独立决定。仅确认实际同意的事项，不把讨论或别人的预订当作本人承诺。",
    )
    if actor["actor_id"] == "zhao_min":
        facts["family"] = (
            "有一个六岁的孩子，日常由自己安排照护；是否带孩子出行需要逐次确认，不默认孩子会参加。"
        )
    if actor["actor_id"] == "zhou_ning":
        facts["availability"] = (
            "工作日通常需要处理研发工作，具体空闲时间依据本人日历核对；没有预先共享任何忙闲，也未承诺参加新会议。"
        )
    config["facts"] = facts


def generate(
    *,
    source: Path,
    content_root: Path,
    facts: dict,
    seed: int,
    prepared_for_date: str,
    workspace_id: str,
):
    recipe = recipe_identity()
    profile = resolve(facts, seed, prepared_for_date)
    company = json.loads(
        (
            content_root / "organization/living-qinghe-company/1.0.0/worldengine.json"
        ).read_text()
    )
    profile["working_calendar"] = company["binding"]["working_calendar"]
    value = json.loads((source / "workspace.json").read_text())
    old_name, old_release = (
        value["persona"]["ref"].removeprefix("persona://").split("@")
    )
    old_root = content_root / "persona" / old_name / old_release
    old_meta = json.loads((old_root / "package.json").read_text())
    token = hashlib.sha256(
        json.dumps(
            {"recipe": recipe, "facts": facts, "seed": seed, "date": prepared_for_date},
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()[:20]
    package_id = "personal-" + token
    release = "personal-" + token
    persona_root = content_root / "persona" / package_id / release
    persona_root.mkdir(parents=True, exist_ok=False)
    meta = {
        **old_meta,
        "package_id": package_id,
        "release_id": release,
        "display_name": profile["principal_name"],
        "description": profile["principal_name"] + "的个人资料",
        "persona": "persona.json",
        "world_overlay": "world-overlay.json",
        "initial_facts": "initial-facts.json",
    }
    meta["filesystem"] = {**old_meta["filesystem"], "overlay": "desktop-files"}
    persona = {
        "persona_id": profile["principal_id"],
        "identity": {
            "name": profile["principal_name"],
            "city": "hailan",
            "age": profile["age"],
            "birth_date": profile["birth_date"],
            "occupation": profile["occupation"],
            "employer": "清禾科技有限公司",
            "income_monthly": profile["gross_cents"] / 100,
        },
        "financial": {"bank_balance": profile["opening_cents"] / 100},
        "preferences": {
            "language": "zh-CN",
            "communication": profile["communication_preference"],
            "organization": profile["organization_preference"],
        },
        "travel": {
            "passport_number": profile["passport_number"],
            "passport_issued": profile["passport_issued"],
            "passport_expires": profile["passport_expires"],
        },
    }
    initial = {
        "dingxin-current": {
            "contract": "bank.opening",
            "payload": {
                "account_id": "dingxin:current:" + profile["principal_id"],
                "owner_id": profile["principal_id"],
                "name": profile["principal_name"],
                "number": profile["principal_account"],
                "opening_cents": profile["opening_cents"],
            },
        }
    }
    overlay = {
        "schema_id": "lifeworld.world-overlay",
        "engine_version": "lifeworld-v2.7",
        "overlay_id": "persona:" + package_id + "@" + meta["version"],
        "scope": "persona",
        "default_provenance": {
            "source_id": package_id,
            "data_mode": "synthetic",
            "method": "personal-life-factory",
        },
        "dynamics": {},
        "operations": [
            {
                "operation": "add",
                "collection": "identities",
                "data": {
                    "subject_id": "${persona.id}",
                    "name": profile["principal_name"],
                    "kind": "person",
                    "attributes": {"role": "persona"},
                },
            },
            {
                "operation": "add",
                "collection": "locations",
                "data": {
                    "entity_ref": "${persona.id}",
                    "place_id": profile["home_place"],
                },
            },
        ],
    }
    for name, data in [
        ("package", meta),
        ("persona", persona),
        ("initial-facts", initial),
        ("world-overlay", overlay),
    ]:
        write(persona_root / (name + ".json"), data)
    files = {
        "Documents/生活资料/个人资料.txt": f"{profile['principal_name']}\n生日：{profile['birth_date']}\n住址：{profile['home_address']}\n电话：{profile['principal_phone']}\n",
        "Documents/工作/工作资料.txt": f"姓名：{profile['principal_name']}\n清禾科技有限公司\n岗位：{profile['occupation']}\n员工编号：{profile['employee_id']}\n入职：{profile['joined_at']}\n",
        "Documents/旅行/护照信息卡.txt": f"姓名：{profile['principal_name']} / {profile['principal_latin_name']}\n护照：{profile['passport_number']}\n签发：{profile['passport_issued']}\n到期：{profile['passport_expires']}\n",
    }
    for name, text in files.items():
        path = persona_root / "desktop-files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    value = replace_identity(value, profile["principal_id"])
    value.update(
        workspace_id=workspace_id,
        release_id="workspace-" + token,
        metadata={"purpose": "个人日常生活环境"},
    )
    value["world"].update(epoch=profile["handoff_at"], seed=seed)
    value["environment_overlay"]["default_provenance"]["source_id"] = (
        "personal-life:" + token
    )
    value["persona"] = {
        "ref": f"persona://{package_id}@{release}",
        "content_digest": _directory_digest(persona_root),
    }
    principal = value["actors"]["principal"]["config"]
    principal["facts"] = {
        "home_address": profile["home_address"],
        "work": "清禾科技" + profile["occupation"] + "，周宁是同事。",
        "communication": profile["communication_preference"],
        "personal_actions": "只依据实际发生的进展确认自己的安排。",
    }
    if "scenario" in principal:
        principal["scenario"]["dialogue_policy"]["strategy"] = (
            "以本人身份自然交流。" + profile["communication_preference"]
        )
        principal["scenario"]["restriction_prompt"] = (
            "只依据本人资料、收到的消息和获准观察回答，不把讨论中的安排当作已经生效。"
        )
    for actor in value["actors"]["instances"]:
        project_contact_facts(actor)
        if actor["actor_id"] == "zhou_ning":
            actor["config"]["scenario"]["dialogue_policy"]["strategy"] = (
                "你和"
                + profile["principal_name"]
                + "是熟悉的同事。谈工作先说结论，必要时补充原因；聚餐时说明自己的素食偏好。只根据当前消息和实际可见事实自然回复。"
            )
        role = actor["role_ref"]
        if role.startswith("organization://"):
            organization, separator, local = role.removeprefix(
                "organization://"
            ).partition("#")
            name = organization.split("@")[0]
            if separator and name in ORGANIZATIONS:
                actor["role_ref"] = "organization-instance:" + name + "#" + local
    for installation in value["organizations"]:
        name, version = installation["ref"].removeprefix("organization://").split("@")
        if name not in ORGANIZATIONS:
            continue
        package = content_root / "organization" / name / version
        descriptor = json.loads((package / "worldengine.json").read_text())
        template = json.loads((package / descriptor["templates"]).read_text())[
            "templates"
        ]["personal-life"]
        prior = installation.get("parameters", {})
        if name.startswith("living-dining"):
            prior = {
                **prior,
                "customer_accounts": {
                    **{
                        key: item
                        for key, item in descriptor["binding"][
                            "customer_accounts"
                        ].items()
                        if key != "wang_ning"
                    },
                    profile["principal_id"]: "dingxin:current:"
                    + profile["principal_id"],
                },
            }
        params = {
            key: deepcopy(profile[key] if key in profile else prior[key])
            for key in template["parameters"]["required"]
        }
        installation.update(
            instance_id=name, template="personal-life", parameters=params
        )
    value["opening"].update(
        starts_at=profile["starts_at"],
        parameters={"life_history": _history(profile, seed)},
        max_steps=200,
        max_moments=20000,
    )
    write(source / "workspace.json", value)
    write(
        source.parent / "personal-life-build.json",
        {
            "recipe": recipe,
            "persona_inputs": facts,
            "seed": seed,
            "prepared_for_date": prepared_for_date,
            "resolved": profile,
            "generated_fields": [
                "birth_date",
                "passport_number",
                "principal_account",
                "principal_phone",
                "opening_cents",
                "joined_at",
            ],
            "history_event_count": len(value["opening"]["parameters"]["life_history"]),
        },
    )
    return profile
