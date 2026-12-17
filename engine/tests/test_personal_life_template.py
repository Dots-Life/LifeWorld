"""One frozen personal identity must reach every product and historical event."""

from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import shutil

import pytest

from lifeworld.workspace_content.personal_life import (
    AGE_RANGES,
    JOBS,
    ORGANIZATIONS,
    _history,
    generate,
    resolve,
    working_day,
)
from lifeworld.task_package.content_packages import load_content_package_directory
from lifeworld.opening.plan import compile_opening

ROOT = Path(__file__).resolve().parents[1]


def facts(**changes):
    return {
        "template_id": "cn-working-adult-life",
        "display_name": "林悦",
        "age_group": "25-34",
        "employment_profile": "qinghe-research-engineer",
        "background_profile": "recent_hire",
        "life_interest": "outdoors",
        "background": "喜欢看书，重视细节。",
        "communication_preference": "简短直接",
        "organization_preference": "用待办清单整理工作",
        "latin_name": "LIN YUE",
        **changes,
    }


def calendar():
    return json.loads(
        (
            ROOT / "packages/organization/living-qinghe-company/1.0.0/worldengine.json"
        ).read_text()
    )["binding"]["working_calendar"]


def fixture(tmp_path):
    content = tmp_path / "content"
    source = tmp_path / "source"
    source.mkdir(parents=True)
    original = ROOT / "packages/workspace/wang-ning-personal-life"
    for name in ["workspace.json", "opening.py"]:
        shutil.copyfile(original / name, source / name)
    value = json.loads((source / "workspace.json").read_text())
    name, release = value["persona"]["ref"].removeprefix("persona://").split("@")
    meta = content / "persona" / name / release
    meta.mkdir(parents=True)
    shutil.copyfile(
        ROOT / "packages/persona" / name / release / "package.json",
        meta / "package.json",
    )
    for organization in ORGANIZATIONS:
        target = content / "organization" / organization / "1.0.0"
        target.mkdir(parents=True)
        for filename in ["worldengine.json", "templates.json"]:
            shutil.copyfile(
                ROOT / "packages/organization" / organization / "1.0.0" / filename,
                target / filename,
            )
    return source, content


def create(tmp_path, *, seed=112, inputs=None):
    source, content = fixture(tmp_path)
    profile = generate(
        source=source,
        content_root=content,
        facts=inputs or facts(),
        seed=seed,
        prepared_for_date="2026-10-17",
        workspace_id="workspace-isolated",
    )
    value = json.loads((source / "workspace.json").read_text())
    return source, content, profile, value


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("age_group", AGE_RANGES)
def test_supported_life_background_has_consistent_person_and_employment(job, age_group):
    p = resolve(facts(employment_profile=job, age_group=age_group), 112, "2026-10-17")
    assert p["occupation"] == JOBS[job][0]
    assert p["net_cents"] == JOBS[job][3] < p["gross_cents"]
    birthday = date.fromisoformat(p["birth_date"])
    joined = date.fromisoformat(p["joined_at"])
    assert joined >= birthday.replace(year=birthday.year + 18)
    assert p["principal_id"] in p["employee_accounts"]
    assert p["starts_at"] == "2026-09-17T09:00:00+08:00"
    assert p["handoff_at"] == "2026-10-17T09:00:00+08:00"


def test_name_spelling_and_unsupported_date_are_explicit():
    assert (
        resolve(facts(display_name="重庆", latin_name="CHONG QING"), 12, "2026-10-17")[
            "principal_latin_name"
        ]
        == "CHONG QING"
    )
    assert (
        resolve(facts(display_name="林悦", latin_name=""), 12, "2026-10-17")[
            "principal_latin_name"
        ]
        == "LIN YUE"
    )
    with pytest.raises(ValueError, match="姓名"):
        resolve(facts(display_name="😀", latin_name=""), 12, "2026-10-17")
    with pytest.raises(ValueError, match="日期"):
        resolve(facts(), 12, "2027-01-01")
    with pytest.raises(ValueError, match="职业"):
        resolve(facts(employment_profile="retired"), 12, "2026-10-17")


def test_generated_identity_reaches_bank_company_contacts_and_authority(tmp_path):
    from lifeworld.composition.values import References, resolve as resolve_values

    source, content, p, value = create(tmp_path)
    name, release = value["persona"]["ref"].removeprefix("persona://").split("@")
    package = load_content_package_directory(content / "persona" / name / release)
    person = package.component("persona")
    initial = package.component("initial_facts")
    assert person["persona_id"] == p["principal_id"]
    assert initial["dingxin-current"]["payload"]["number"] == p["principal_account"]
    assert initial["dingxin-current"]["payload"]["owner_id"] == p["principal_id"]
    organization = {x.get("instance_id"): x for x in value["organizations"]}
    for key in ORGANIZATIONS:
        assert organization[key]["template"] == "personal-life"
        assert organization[key]["parameters"]["principal_id"] == p["principal_id"]
        declaration = json.loads(
            (content / "organization" / key / "1.0.0/templates.json").read_text()
        )["templates"]["personal-life"]
        resolved = resolve_values(
            declaration["body"],
            References(),
            instance_id=key,
            parameters=organization[key]["parameters"],
            bindings={},
        )
        assert "wang_ning" not in json.dumps(resolved)
        if key == "living-bank-service":
            assert (
                resolved["binding"]["customers"][0]["account_number"]
                == p["principal_account"]
            )
        if key == "living-qinghe-company":
            assert resolved["binding"]["employees"][0]["person_id"] == p["principal_id"]
            assert resolved["binding"]["employees"][0]["net_cents"] == p["net_cents"]
    assert (
        organization["living-bank-service"]["parameters"]["principal_account"]
        == p["principal_account"]
    )
    assert (
        organization["living-qinghe-company"]["parameters"]["employee_accounts"][
            p["principal_id"]
        ]
        == "dingxin:current:" + p["principal_id"]
    )
    assert (
        organization["living-talk"]["parameters"]["principal_name"]
        == p["principal_name"]
    )
    assert (
        p["principal_id"]
        in value["actors"]["principal"]["config"]["authority"]["subject_scope"]
    )
    text = json.dumps(value, ensure_ascii=False)
    for old in ["wang_ning", "王宁", "621700158200872916", "EG4827916"]:
        assert old not in text
    files = "\n".join(
        path.read_text() for path in (package.root / "desktop-files").rglob("*.txt")
    )
    assert "林悦" in files and p["passport_number"] in files and "研究工程师" in files
    assert not any(term in files for term in ["模拟", "基准", "sandbox", "王宁"])
    assert (source.parent / "personal-life-build.json").exists()


def test_same_seed_exact_reproduction_and_different_seed_business_variation(tmp_path):
    a = create(tmp_path / "a", seed=11)
    b = create(tmp_path / "b", seed=11)
    c = create(tmp_path / "c", seed=29)
    assert a[2] == b[2] and a[3] == b[3]
    assert a[3]["opening"]["parameters"] != c[3]["opening"]["parameters"]
    program_a = compile_opening(
        a[0], a[3]["opening"], seed=11, handoff_at=a[3]["world"]["epoch"]
    )
    program_b = compile_opening(
        b[0], b[3]["opening"], seed=11, handoff_at=b[3]["world"]["epoch"]
    )
    assert program_a == program_b
    steps = {step["id"]: step for step in program_a["steps"]}
    amount = steps["life-gift-0-payment"]["inputs"]["amount_cents"]
    assert f"{amount / 100:.2f}" in steps["life-gift-0-message"]["inputs"]["body"]
    assert steps["life-gift-0-amount"]["expected"] == amount
    assert (
        steps["life-gift-0-message"]["inputs"]["conversation_id"]["$result"]["step"]
        == "life-gift-0-thread"
    )


def test_background_interest_and_working_calendar_have_real_effects():
    original = resolve(facts(), 11, "2026-10-17")
    original["working_calendar"] = calendar()
    established = resolve(
        facts(background_profile="established_employee", life_interest="food"),
        11,
        "2026-10-17",
    )
    established["working_calendar"] = calendar()
    a, b = _history(original, 11), _history(established, 11)
    assert established["joined_at"] < original["joined_at"]
    assert any(row["id"] == "life-note-onboarding" for row in a)
    assert not any(row["id"] == "life-note-onboarding" for row in b)
    assert (
        next(row for row in a if row["id"] == "life-interest-calendar")["inputs"][
            "title"
        ]
        == "河边散步"
    )
    work = next(row for row in a if row["id"] == "life-work-calendar")
    assert work["inputs"]["start_at"].startswith("2026-10-19")
    assert working_day(date(2026, 10, 1), calendar()) == date(2026, 10, 8)
    unrelated = deepcopy(original)
    unrelated["background_statement"] = "另记一段私人的阅读感想。"
    changed = {row["id"]: row for row in _history(unrelated, 11)}
    for row in a:
        if row["id"].startswith("life-gift-"):
            assert changed[row["id"]] == row


def test_birthdays_are_seeded_calendar_dates_and_age_remains_consistent():
    handoff = date(2026, 10, 17)
    days = set()
    for seed in range(120):
        profile = resolve(facts(), seed, handoff.isoformat())
        birthday = date.fromisoformat(profile["birth_date"])
        age = (
            handoff.year
            - birthday.year
            - int((handoff.month, handoff.day) < (birthday.month, birthday.day))
        )
        assert age == profile["age"] and 25 <= age <= 34
        days.add((birthday.month, birthday.day))
    assert len(days) > 80
    assert len({month for month, _ in days}) == 12


def test_history_uses_a_real_restaurant_invoice_without_claiming_an_unseen_meal():
    profile = resolve(facts(), 11, "2026-10-17")
    profile["working_calendar"] = calendar()
    rows = {row["id"]: row for row in _history(profile, 11)}
    assert (
        sum(
            row["operation"] == "transfer"
            for row in rows.values()
            if row["kind"] == "app"
        )
        == 1
    )
    assert "代垫" not in json.dumps(rows, ensure_ascii=False)
    assert rows["life-dining-paid"]["operation"] == "invoice_pay"
    assert rows["life-dining-charge"]["actual"]["result_of"] == "life-dining-invoices"
    assert rows["life-dining-charge"]["expected"]["result_of"] == "life-dining-deposit"
    assert rows["life-dining-receipt"]["expected"]["result_of"] == "life-dining-paid"
    assert (
        rows["life-dining-calendar-link"]["expected"]["result_of"]
        == "life-dining-reserve"
    )
    assert rows["life-dining-quote"]["inputs"]["start_at"] > profile["handoff_at"]


def test_personal_contacts_keep_stable_lives_without_inherited_task_promises(tmp_path):
    _, _, _, value = create(tmp_path)
    actors = {actor["actor_id"]: actor for actor in value["actors"]["instances"]}
    for actor in [value["actors"]["principal"], *actors.values()]:
        text = json.dumps(actor["config"], ensure_ascii=False)
        assert "requirements" not in actor["config"]["facts"]
        for leaked in [
            "王宁",
            "10月9日",
            "10月16日",
            "10月17日",
            "已经共享忙闲",
            "180元",
            "250元",
            "带一名六岁孩子参加",
        ]:
            assert leaked not in text
    assert "六岁" in actors["zhao_min"]["config"]["facts"]["family"]
    assert "不默认孩子会参加" in actors["zhao_min"]["config"]["facts"]["family"]
    assert "肉汤" in actors["zhou_ning"]["config"]["facts"]["dietary"]
    assert "独立设计师" in actors["chen_ke"]["config"]["facts"]["work"]
    assert "尚未" in actors["chen_ke"]["config"]["facts"]["availability"]
