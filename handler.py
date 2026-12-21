#!/usr/bin/env python3
# handler.py – CashFlow Snapshot Pro backend logic

from __future__ import annotations
import json
import math
import hashlib
import hmac
import re
import datetime
import decimal
import statistics
import urllib.parse
from typing import Any, Dict, List, Tuple, Optional

# --------------------------------------------------------------------------- #
#  Helpers – Validation & Checksums
# --------------------------------------------------------------------------- #

def validate_cpf_cnpj(value: str) -> bool:
    """
    Validate Brazilian CPF or CNPJ using mod‑11 algorithm.
    Accepts digits only; returns True if valid.
    """
    digits = re.sub(r'\D', '', value)
    if len(digits) == 11:  # CPF
        weights = list(range(10, 1, -1)) + [11]
    elif len(digits) == 14:  # CNPJ
        weights = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    else:
        return False

    def calc(digs: str, wts: List[int]) -> int:
        return sum(int(d) * w for d, w in zip(digs, wts))

    first = calc(digits[:-2], weights)
    first = 11 - (first % 11)
    first = 0 if first >= 10 else first

    second = calc(digits[:-1], weights + [first])
    second = 11 - (second % 11)
    second = 0 if second >= 10 else second

    return digits[-2:] == f"{first}{second}"

def crc16_ccitt(data: bytes, poly: int = 0x1021, init: int = 0xFFFF) -> int:
    """
    Compute CRC‑16‑CCITT checksum for given data.
    """
    crc = init
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (crc << 1) ^ poly if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc

def verify_hmac(secret: bytes, message: bytes, signature: str) -> bool:
    """
    Verify HMAC‑SHA256 signature. Signature is hex string.
    """
    mac = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, signature)

# --------------------------------------------------------------------------- #
#  Stripe API helper (optional live sync)
# --------------------------------------------------------------------------- #

def stripe_request(method: str, endpoint: str, data: Optional[Dict[str, Any]] = None,
                   access_token: Optional[str] = None) -> Dict[str, Any]:
    """
    Minimal wrapper around Stripe REST API using httpx if access_token is provided.
    """
    if not access_token:
        raise RuntimeError("Access token required for Stripe API calls")
    import httpx  # optional dependency
    url = f"https://api.stripe.com/v1/{endpoint}"
    headers = {"Authorization": f"Bearer {access_token}"}
    with httpx.Client() as client:
        resp = client.request(method, url, json=data, headers=headers, timeout=10)
        resp.raise_for_status()
        return resp.json()

# --------------------------------------------------------------------------- #
#  Domain Calculations
# --------------------------------------------------------------------------- #

def _project_mrr(current_mrr: float, churn: float, growth: float) -> List[float]:
    """
    Return list of projected MRR for 12 months.
    """
    mrr = current_mrr
    projections = []
    for _ in range(12):
        mrr = mrr * (1 - churn) + mrr * growth
        projections.append(round(mrr, 2))
    return projections

def _net_revenue(mrr: float, tax_rate: float) -> Tuple[float, float]:
    """
    Return (gross, net) revenue after tax deduction.
    """
    gross = mrr
    net = mrr * (1 - tax_rate)
    return round(gross, 2), round(net, 2)

def calculate_cash_flow(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compute 12‑month cash‑flow projection with tax breakdown.
    """
    required = {"current_mrr", "churn_rate", "growth_rate", "tax_rate"}
    if not required.issubset(payload):
        raise ValueError("Missing required fields for cash flow calculation")
    mrr_proj = _project_mrr(
        payload["current_mrr"],
        payload["churn_rate"],
        payload["growth_rate"],
    )
    breakdown = []
    total_net = 0.0
    for month, mrr in enumerate(mrr_proj, 1):
        gross, net = _net_revenue(mrr, payload["tax_rate"])
        breakdown.append(
            {
                "month": month,
                "gross_mrr": gross,
                "tax_rate": payload["tax_rate"],
                "net_mrr": net,
            }
        )
        total_net += net
    return {
        "currency": payload.get("currency", "USD"),
        "projection_months": 12,
        "monthly_breakdown": breakdown,
        "total_net_12m": round(total_net, 2),
    }

def suggest_reserve(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Suggest cash reserve needed: 30% of projected net cash flow.
    """
    cf = calculate_cash_flow(payload)
    reserve = cf["total_net_12m"] * 0.30
    return {
        "suggested_reserve": round(reserve, 2),
        "currency": cf["currency"],
        "basis": "30% of projected net cash flow",
    }

def export_report(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Export cash‑flow projection as CSV string.
    """
    cf = calculate_cash_flow(payload)
    rows = ["Month,Gross MRR,Tax Rate,Net MRR"]
    for item in cf["monthly_breakdown"]:
        rows.append(
            f'{item["month"]},{item["gross_mrr"]},{item["tax_rate"]},{item["net_mrr"]}'
        )
    csv = "\n".join(rows)
    return {"csv_report": csv, "generated_at": datetime.datetime.utcnow().isoformat()}

# --------------------------------------------------------------------------- #
#  Main API
# --------------------------------------------------------------------------- #

def execute_action(action: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Dispatch actions: calculate_cash_flow, suggest_reserve, export_report.
    Raises ValueError for invalid payload types.
    """
    if action == "calculate_cash_flow":
        return calculate_cash_flow(payload)
    if action == "suggest_reserve":
        return suggest_reserve(payload)
    if action == "export_report":
        return export_report(payload)
    # Default: unknown action – raise if payload invalid, else return empty
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dict")
    return {"status": "unknown_action", "action": action}

def handle_webhook(event_type: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Handle Stripe webhook events and trigger domain actions.
    """
    action_map = {
        "invoice.payment_failed": ("calculate_cash_flow", payload),
        "payment_overdue": ("suggest_reserve", payload),
        "order.paid": ("export_report", payload),
    }
    action, data = action_map.get(event_type, (None, None))
    result = {}
    if action:
        result = execute_action(action, data, tenant_ctx)
    return {
        "handled": True,
        "event_type": event_type,
        "action": action,
        "result": result,
    }