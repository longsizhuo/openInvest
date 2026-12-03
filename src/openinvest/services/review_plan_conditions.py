"""Review-plan conditions, units and price relations, without any plan storage or notifications."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import math
import operator
import re
from typing import Any

from openinvest.core.evidence_eligibility import EvidenceUnavailable

OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}

_BANK_SIDE_METRICS = {"bank_bid", "bank_ask"}

_GOLD_FX_METRIC = "futures_fx_cny_per_gram"

_NAMED_GOLD_METRIC = "named_gold_close_usd_per_oz"

METRICS = {
    "quote_price",
    "price_cny_per_gram",
    _GOLD_FX_METRIC,
    _NAMED_GOLD_METRIC,
    "vix",
    "rsi",
    "price_vs_ma20_pct",
    "price_vs_ma120_pct",
} | _BANK_SIDE_METRICS

_BANK_GOLD_SYMBOL = "BOT-CNY-GOLD"

_BANK_GOLD_SOURCE = "bank_of_taiwan_gold_passbook_after_hours"

_BANK_GOLD_PLAN_METRICS = {"quote_price", "price_cny_per_gram"} | _BANK_SIDE_METRICS

_BANK_GOLD_PLAN_METRIC_ERROR = "native_bank_plan_metric_unavailable"


def quote_unit(symbol: str) -> str | None:
    from openinvest.calc.regime_probability import quote_currency_iso

    symbol = symbol.upper()
    # Some exchanges quote in subunits (e.g. pence) or multiple currencies.
    # A currency suffix alone is insufficient to certify the native price scale.
    if symbol.endswith((".L", ".JO", ".TA")):
        return None
    if symbol == _BANK_GOLD_SYMBOL:
        return "CNY/g"
    if symbol == "GC=F":
        return "USD/oz"
    if symbol == "^TNX":
        return "percent"
    if symbol.startswith("^"):
        return "points"
    if symbol.startswith("FUND:"):
        return "CNY/unit"
    if symbol.endswith("=X") and len(symbol[:-2]) in (3, 6):
        return symbol[:-2][-3:] + "/unit"
    return f"{quote_currency_iso(symbol) or 'UNKNOWN'}/unit"


def canonical_unit(metric: str, unit):
    if not isinstance(unit, str):
        return unit
    unit = unit.strip()
    if metric == "quote_price" and unit in {"HKD", "AUD"}:
        return unit + "/unit"
    if metric == "quote_price" and (match := re.fullmatch(r"([A-Z]{3})/(?:share|shares|股|份|unit)", unit)):
        return match[1] + "/unit"
    return {"%": "percent", "点": "points", "point": "points", "CNY/克": "CNY/g"}.get(unit, unit)


def canonical_spec(spec: dict) -> dict:
    # Interpret equivalent unit spelling without moving a saved target or expiry.
    return {
        **spec,
        "conditions": [{**c, "unit": canonical_unit(c.get("metric"), c.get("unit"))} for c in spec["conditions"]],
    }


def _unsupported_bank_plan_metric(symbol, conditions):
    return (
        symbol.upper() == _BANK_GOLD_SYMBOL
        and isinstance(conditions, list)
        and any(
            isinstance(condition, dict) and condition.get("metric") not in _BANK_GOLD_PLAN_METRICS
            for condition in conditions
        )
    )


def validate_plan(plan: Any, now: datetime, symbol: str, *, purpose="review", _existing=False) -> dict:
    if not isinstance(plan, dict):
        raise EvidenceUnavailable("review_plan must be an object")
    try:
        expires = datetime.fromisoformat(str(plan.get("expires_at", "")))
    except ValueError as exc:
        raise EvidenceUnavailable("review_plan requires an ISO-8601 expiry") from exc
    if expires.tzinfo is None or expires <= now:
        raise EvidenceUnavailable("review_plan requires a future expiry with timezone")
    conditions = plan.get("conditions")
    if "next_bank_posting" in plan:
        reason = plan.get("change_reason")
        if (
            plan["next_bank_posting"] is not True
            or symbol.upper() != _BANK_GOLD_SYMBOL
            or purpose not in ("review", "reassessment")
            or conditions != []
            or plan.get("logic", "all") != "all"
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise EvidenceUnavailable("invalid_next_bank_posting_plan")
        if purpose == "reassessment" and expires > now + timedelta(days=7):
            raise EvidenceUnavailable("reassessment_expiry_exceeds_seven_days")
        return {
            "conditions": [],
            "logic": "all",
            "expires_at": expires.isoformat(),
            "intent": "review_only",
            "next_bank_posting": True,
        }
    if purpose == "reassessment":
        raise EvidenceUnavailable("reassessment_requires_next_bank_posting")
    if not isinstance(conditions, list) or not 1 <= len(conditions) <= 8:
        raise EvidenceUnavailable("review_plan requires 1 to 8 explicit conditions")
    for c in conditions:
        if (
            not isinstance(c, dict)
            or not isinstance(c.get("metric"), str)
            or c["metric"] not in METRICS
            or not isinstance(c.get("op"), str)
            or c["op"] not in OPS
            or not isinstance(c.get("unit"), str)
            or not c["unit"]
            or isinstance(c.get("value"), bool)
            or not isinstance(c.get("value"), (int, float))
            or not math.isfinite(c["value"])
        ):
            raise EvidenceUnavailable("invalid review condition or missing price unit")
    if _unsupported_bank_plan_metric(symbol, conditions):
        raise EvidenceUnavailable(_BANK_GOLD_PLAN_METRIC_ERROR)
    expected_units = {
        "quote_price": quote_unit(symbol),
        "price_cny_per_gram": "CNY/g",
        _GOLD_FX_METRIC: "CNY/g",
        _NAMED_GOLD_METRIC: "USD/oz",
        "bank_bid": "CNY/g",
        "bank_ask": "CNY/g",
        "vix": "points",
        "rsi": "points",
        "price_vs_ma20_pct": "percent",
        "price_vs_ma120_pct": "percent",
    }
    conditions = [{**c, "unit": canonical_unit(c["metric"], c["unit"])} for c in conditions]
    for c in conditions:
        if c["metric"] == _GOLD_FX_METRIC and symbol.upper() != "GC=F":
            raise EvidenceUnavailable("futures_fx_reference_requires_gc_f")
        if c["metric"] == _NAMED_GOLD_METRIC and symbol != "GC=F":
            raise EvidenceUnavailable("named_gold_close_requires_gc_f")
        if c["metric"] == "price_cny_per_gram" and symbol.upper() == "GC=F" and not _existing:
            raise EvidenceUnavailable(
                "native_bank_price_unavailable_for_gc_f; use futures_fx_cny_per_gram for a reference review"
            )
        if c["metric"] in _BANK_SIDE_METRICS and symbol.upper() != _BANK_GOLD_SYMBOL:
            raise EvidenceUnavailable("bank_side_metric_requires_native_bank_product")
        if expected_units[c["metric"]] is None:
            raise EvidenceUnavailable(f"native_quote_unit_unverified: {symbol}")
        if c["unit"] != expected_units[c["metric"]] or (
            c["metric"] == "price_cny_per_gram" and symbol.upper() not in ("GC=F", _BANK_GOLD_SYMBOL)
        ):
            raise EvidenceUnavailable(
                f"review condition unit/asset mismatch: {c['metric']} requires {expected_units[c['metric']]}"
            )
    if plan.get("logic", "all") not in ("all", "any"):
        raise EvidenceUnavailable("invalid condition logic")
    return {
        "conditions": conditions,
        "logic": plan.get("logic", "all"),
        "expires_at": expires.isoformat(),
        "intent": "review_only",
    }


def check_conditions(spec: dict, observations: dict) -> bool:
    results = []
    for c in spec["conditions"]:
        value = observations.get(c["metric"])
        if (
            not isinstance(value, dict)
            or canonical_unit(c["metric"], value.get("unit")) != canonical_unit(c["metric"], c["unit"])
            or value.get("stale")
            or not isinstance(value.get("value"), (int, float))
            or not math.isfinite(value["value"])
        ):
            results.append(False)
        else:
            results.append(OPS[c["op"]](value["value"], c["value"]))
    return bool(results) and (all(results) if spec.get("logic") == "all" else any(results))


def _uses_fx_reference(spec):
    conditions = spec.get("conditions") if isinstance(spec, dict) else None
    return isinstance(conditions, list) and any(
        isinstance(c, dict) and c.get("metric") == _GOLD_FX_METRIC for c in conditions
    )


def _uses_named_gold_close(spec):
    return (
        isinstance(spec, dict)
        and isinstance(spec.get("conditions"), list)
        and any(isinstance(row, dict) and row.get("metric") == _NAMED_GOLD_METRIC for row in spec["conditions"])
    )


def bank_opportunity_price_constraints(spec):
    """Combine individual lower bounds using bid <= midpoint <= ask."""
    conditions = spec.get("conditions") if isinstance(spec, dict) else None
    logic = spec.get("logic", "all") if conditions else None
    if not isinstance(conditions, list) or not conditions or logic not in ("all", "any"):
        return None
    if any(
        not isinstance(row, dict)
        or not isinstance(row.get("metric"), str)
        or row["metric"] not in _BANK_GOLD_PLAN_METRICS
        or canonical_unit(row["metric"], row.get("unit")) != "CNY/g"
        or not isinstance(row.get("op"), str)
        or row["op"] not in OPS
        or type(row.get("value")) not in (int, float)
        or not Decimal(str(row["value"])).is_finite()
        for row in conditions
    ):
        return None

    lower = [
        (index, row["metric"], (Decimal(str(row["value"])), row["op"] == ">"))
        for index, row in enumerate(conditions)
        if row["op"] in (">", ">=")
    ]
    bid = [bound for _, metric, bound in lower if metric == "bank_bid"]
    upstream = [bound for _, metric, bound in lower if metric != "bank_ask"]
    implied = [
        index
        for index, metric, bound in lower
        if metric == "bank_ask" and logic == "all" and any(other >= bound for other in upstream)
    ]
    floor = None
    if lower and (logic == "all" or len(lower) == len(conditions)):
        combine = max if logic == "all" else min
        value, strict = combine(bound for _, _, bound in lower)
        floor = {"operator": ">" if strict else ">=", "value": format(value, "f"), "unit": "CNY/g"}
    return {
        "ask_lower_bound_before_fees": floor,
        "ask_lower_conditions_implied_by_bid_or_midpoint": implied,
        "explicit_bid_lower_bound_required": bool(bid) if logic == "all" else len(bid) == len(conditions),
    }
