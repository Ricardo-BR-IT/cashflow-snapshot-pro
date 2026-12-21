# test_handler.py
import datetime
import json
import re
from typing import Dict, Any

import pytest

from handler import (
    execute_action,
    handle_webhook,
    calculate_cash_flow,
    suggest_reserve,
    export_report,
)


# --------------------------------------------------------------------------- #
# Helper payloads
# --------------------------------------------------------------------------- #

BASE_PAYLOAD = {
    "current_mrr": 50_000,
    "churn_rate": 0.02,
    "growth_rate": 0.05,
    "tax_rate": 0.15,
    "currency": "USD",
    # extra fields that the domain logic ignores
    "avg_revenue_per_user": 100,
    "payment_cycle_days": 30,
}


def _strip_iso(s: str) -> str:
    """Return only the date‑time part without timezone for simple comparison."""
    return re.sub(r"\.\d+Z?$", "", s)


# --------------------------------------------------------------------------- #
# 1. Primary action – calculate_cash_flow
# --------------------------------------------------------------------------- #

def test_calculate_cash_flow_basic_invariants():
    result = calculate_cash_flow(BASE_PAYLOAD)

    # top‑level keys
    assert set(result) == {
        "currency",
        "projection_months",
        "monthly_breakdown",
        "total_net_12m",
    }

    # static values
    assert result["currency"] == "USD"
    assert result["projection_months"] == 12

    # monthly breakdown length & content
    breakdown = result["monthly_breakdown"]
    assert isinstance(breakdown, list) and len(breakdown) == 12

    # each month dict shape
    for month_dict in breakdown:
        assert set(month_dict) == {"month", "gross_mrr", "tax_rate", "net_mrr"}
        assert isinstance(month_dict["month"], int)
        assert isinstance(month_dict["gross_mrr"], float)
        assert isinstance(month_dict["net_mrr"], float)
        assert month_dict["tax_rate"] == 0.15

    # total net equals sum of monthly nets (rounded to 2 decimals)
    summed = round(sum(m["net_mrr"] for m in breakdown), 2)
    assert summed == result["total_net_12m"]


# --------------------------------------------------------------------------- #
# 2. Secondary actions with edge‑case values
# --------------------------------------------------------------------------- #

def test_suggest_reserve_and_export_report_edge_cases():
    # Edge case: zero churn, high growth, zero tax
    payload = {
        "current_mrr": 10_000,
        "churn_rate": 0.0,
        "growth_rate": 0.20,
        "tax_rate": 0.0,
        "currency": "EUR",
    }

    # ---- suggest_reserve ----
    reserve_res = suggest_reserve(payload)
    assert set(reserve_res) == {"suggested_reserve", "currency", "basis"}
    assert reserve_res["currency"] == "EUR"
    # reserve should be 30 % of total net (which equals total gross here)
    cf = calculate_cash_flow(payload)
    expected_reserve = round(cf["total_net_12m"] * 0.30, 2)
    assert reserve_res["suggested_reserve"] == expected_reserve

    # ---- export_report ----
    report_res = export_report(payload)
    assert set(report_res) == {"csv_report", "generated_at"}
    csv = report_res["csv_report"]
    lines = csv.splitlines()
    # header + 12 months
    assert len(lines) == 13
    assert lines[0] == "Month,Gross MRR,Tax Rate,Net MRR"
    # verify first data line matches calculate_cash_flow output
    first_month = cf["monthly_breakdown"][0]
    expected_first = f'{first_month["month"]},{first_month["gross_mrr"]},{first_month["tax_rate"]},{first_month["net_mrr"]}'
    assert lines[1] == expected_first
    # generated_at must be a valid ISO‑8601 timestamp (rough check)
    iso = report_res["generated_at"]
    datetime.datetime.fromisoformat(_strip_iso(iso))


# --------------------------------------------------------------------------- #
# 3. Webhook handling
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "event_type,expected_action",
    [
        ("invoice.payment_failed", "calculate_cash_flow"),
        ("payment_overdue", "suggest_reserve"),
        ("order.paid", "export_report"),
    ],
)
def test_handle_webhook_maps_to_correct_action(event_type: str, expected_action: str):
    payload = BASE_PAYLOAD.copy()
    tenant_ctx: Dict[str, Any] = {}

    response = handle_webhook(event_type, payload, tenant_ctx)

    assert response["handled"] is True
    assert response["event_type"] == event_type
    assert response["action"] == expected_action
    # result must be a dict produced by the corresponding action
    assert isinstance(response["result"], dict)
    # sanity: result contains a key unique to each action
    if expected_action == "calculate_cash_flow":
        assert "monthly_breakdown" in response["result"]
    elif expected_action == "suggest_reserve":
        assert "suggested_reserve" in response["result"]
    elif expected_action == "export_report":
        assert "csv_report" in response["result"]


def test_handle_webhook_unknown_event():
    resp = handle_webhook("unknown.event", {}, {})
    assert resp["handled"] is True
    assert resp["action"] is None
    assert resp["result"] == {}


# --------------------------------------------------------------------------- #
# 4. Boundary / invalid payload resilience
# --------------------------------------------------------------------------- #

def test_execute_action_invalid_payload_and_unknown_action():
    # Missing required fields – should raise ValueError from calculate_cash_flow
    incomplete = {"current_mrr": 1_000}
    with pytest.raises(ValueError):
        execute_action("calculate_cash_flow", incomplete, {})

    # Payload not a dict for unknown action – should raise ValueError
    with pytest.raises(ValueError):
        execute_action("some_unknown", "not_a_dict", {})

    # Unknown action with valid dict – returns status dict
    unknown_res = execute_action("some_unknown", {"foo": "bar"}, {})
    assert unknown_res == {"status": "unknown_action", "action": "some_unknown"}