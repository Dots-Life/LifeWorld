"""Calendar-date coverage joins use the same closed contract in both runtimes."""

from types import SimpleNamespace

import pytest

from lifeworld.verifier.record_contract import RecordSelectionError, validate_selector
from lifeworld.verifier.record_projection import _expected, _matches


def selector(bound):
    return {
        "source": {
            "kind": "package",
            "instance_id": "issuer",
            "record_type": "requests",
        },
        "where": {"start_date": bound},
        "field": "digest",
        "reducer": "list",
        "at": "current",
    }


@pytest.mark.parametrize(
    "op,actual,bound,result",
    [
        ("date_on_or_before", "2026-09-28", "2026-09-29", True),
        ("date_on_or_before", "2026-09-29", "2026-09-29", True),
        ("date_on_or_before", "2026-09-30", "2026-09-29", False),
        ("date_on_or_after", "2026-10-08", "2026-10-08", True),
        ("date_on_or_after", "2026-10-07", "2026-10-08", False),
        ("date_on_or_after", "2028-02-29", "2028-02-28", True),
    ],
)
def test_calendar_comparisons_are_inclusive_and_cross_month_safe(
    op, actual, bound, result
):
    raw = {op: bound}
    validate_selector(selector(raw))
    assert _matches(actual, _expected(None, raw, {})) is result


@pytest.mark.parametrize(
    "bad",
    [
        None,
        True,
        20261008,
        1.5,
        "20261008",
        "2026-2-01",
        "2026-02-29",
        "2026-10-08T00:00:00+08:00",
        "2026-10-08 ",
        {},
        [],
    ],
)
def test_date_bound_and_actual_values_fail_closed(bad):
    with pytest.raises(RecordSelectionError):
        validate_selector(selector({"date_on_or_before": bad}))
    with pytest.raises(RecordSelectionError):
        _matches(bad, {"date_on_or_before": "2026-10-08"})


@pytest.mark.parametrize(
    "bound",
    [
        {"date_before": "2026-10-08"},
        {"date_on_or_before": "2026-10-08", "date_on_or_after": "2026-10-07"},
        {"date_on_or_before": {"truth": "agent_file"}},
        {"date_on_or_before": {"requirement": {"id": "range"}}},
        {
            "date_on_or_before": {
                "requirement": {"id": "range", "field": "start", "extra": True}
            }
        },
    ],
)
def test_unknown_operators_nested_joins_and_malformed_references_are_rejected(bound):
    with pytest.raises(RecordSelectionError):
        validate_selector(selector(bound))


def test_current_committed_requirement_is_used_and_malformed_values_rejected():
    state = {
        "requirement_contracts": [{"id": "range"}],
        "effective_requirements": {"range": {"values": {"start": "2026-10-08"}}},
    }
    runtime = SimpleNamespace(
        registry=SimpleNamespace(registrations=lambda: [SimpleNamespace(state=state)])
    )
    world = SimpleNamespace(actor_runtime=runtime)
    bound = {"date_on_or_before": {"requirement": {"id": "range", "field": "start"}}}
    validate_selector(selector(bound))
    assert _expected(world, bound, {}) == {"date_on_or_before": "2026-10-08"}
    state["effective_requirements"]["range"]["values"]["start"] = "2026-10-07"
    assert not _matches("2026-10-08", _expected(world, bound, {}))
    state["effective_requirements"]["range"]["values"]["start"] = None
    with pytest.raises(RecordSelectionError):
        _expected(world, bound, {})
