"""Persistent review conditions. A trigger requests review, never authorizes a trade."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import json
import logging
import math
import os
import re
import uuid
from typing import Any

from openinvest.core.evidence_eligibility import EvidenceUnavailable, digest, read_sealed_record
from openinvest.core.memory_store import MemoryStore, append_jsonl
from openinvest.services.review_plan_conditions import (
    OPS as OPS,
    _GOLD_FX_METRIC,
    _NAMED_GOLD_METRIC,
    METRICS as METRICS,
    _BANK_GOLD_SYMBOL,
    _BANK_GOLD_SOURCE,
    _BANK_GOLD_PLAN_METRIC_ERROR,
    quote_unit,
    canonical_unit as canonical_unit,
    canonical_spec,
    _unsupported_bank_plan_metric,
    validate_plan,
    check_conditions,
    _uses_fx_reference,
    _uses_named_gold_close,
    bank_opportunity_price_constraints,
)
from openinvest.services.review_plan_delivery import plan_notice_current as plan_notice_current, queue_plan_reviews
from openinvest.utils.symbols import safe_symbol

_GOLD_HOLDER_MARKET = "reviewed_gold_holder_market"
_NOT_FETCHED = object()
_PLAN_FIELDS = {"review": "review_plan", "risk": "risk_review_plan", "reassessment": "reassessment_plan"}
_HISTORICAL_REASONING_NOTE = (
    "旧判断、原期限和原市场输入只用于比较哪条依据延续或失效。期限未知时保持未知，不把计划到期日当第五盘。"
    "用本轮独立行情和本轮起点形成新判断；旧判断不属于本轮新增市场证据。"
)


log = logging.getLogger(__name__)


class NativeBankQuoteUnavailable(EvidenceUnavailable):
    """A recognized native quote cannot be used at the requested time."""


class PlanBrief(str):
    def __new__(cls, text, parents=(), bindings=(), bank_triggers=()):
        value = super().__new__(cls, text)
        value.plan_refs = list(parents)
        value.plan_bindings = list(bindings)
        value.bank_triggers = list(bank_triggers)
        return value


def _plan_payload(record):
    payload = {
        key: record.get(key)
        for key in (
            "symbol",
            "purpose",
            "plan_id",
            "spec",
            "created_at",
            "evidence_id",
            "replaces_plan_id",
            "change_reason",
            "execution_authorized",
        )
    }
    for key in ("review_scope", "named_gold_contract"):
        if key in record:
            payload[key] = record[key]
    return payload


def _key(symbol: str, purpose: str) -> str:
    if purpose not in _PLAN_FIELDS:
        raise ValueError("unsupported review plan purpose")
    prefix = "" if purpose == "review" else purpose + "_"
    return f"review_plan_{prefix}{safe_symbol(symbol)}"


def plan_purposes(symbol):
    return tuple(_PLAN_FIELDS) if symbol.upper() == _BANK_GOLD_SYMBOL else ("review", "risk")


def _now(now=None):
    return now or datetime.now(timezone.utc)


def _enabled_named_gold_contract(store):
    strategy = store.read("strategy")
    return next(
        (
            row.get("gold_review_contract")
            for row in (strategy.get("target_assets", []) if strategy else [])
            if isinstance(row, dict) and row.get("symbol") == "GC=F"
        ),
        None,
    )


def _named_gold_trigger(record, observation, at):
    from openinvest.services.gold_named_review import validate_named_gold_close
    from openinvest.utils.market_observation import utc_time

    contract = record.get("named_gold_contract")
    if not contract:
        return None
    checked = validate_named_gold_close(observation, contract=contract, as_of=at)
    if checked is None or not utc_time(record["created_at"]) < utc_time(checked["observed_at"]):
        return None
    observed = {_NAMED_GOLD_METRIC: {"value": checked["price"], "unit": "USD/oz"}}
    if not check_conditions(record["spec"], observed):
        return None
    return {"evidence_mode": "named_gold_close", "processed_at": at.isoformat(), "named_close": checked}


def _named_gold_parent_observation(store, decision_id):
    from openinvest.services.gold_named_review import validate_named_gold_close

    sealed = read_sealed_record(store.root / ".evidence/decisions" / (decision_id + ".json"), id_field="decision_id")
    parent = sealed["payload"]
    ident = parent["context_id"]
    if (
        parent["decision_id"] != decision_id
        or parent["symbol"] != "GC=F"
        or not re.fullmatch(r"[a-f0-9]{32}", ident or "")
    ):
        return None
    sealed = read_sealed_record(store.root / ".evidence/contexts" / (ident + ".json"), id_field="context_id")
    context = sealed["payload"]
    if context["context_id"] != ident or context["symbol"] != "GC=F":
        return None
    return validate_named_gold_close(context["inputs"].get("named_gold_close"), as_of=context["prepared_at"])


def _capture_gold_reference(now):
    from openinvest.services.price_alerts import fetch_quote
    from openinvest.utils.market_observation import observation_now
    from openinvest.utils.quotes import gold_reference_plan_observation

    quote = fetch_quote(
        "GC=F", {"symbol": "GC=F", "proxy_kind": "gold_cny_per_gram", "cost_currency": "CNY", "unit_label": "克"}
    )
    at = now if now is not None else observation_now()
    return gold_reference_plan_observation(quote, at), at


def _fx_trigger_inputs(record, reference, other, at):
    from openinvest.utils.market_observation import utc_time
    from openinvest.utils.quotes import validate_gold_reference_plan_observation

    # Only this explicit metric takes a two-leg observation. A scalar submitted
    # for it, or a reference supplied for a bank bid/ask, cannot count.
    relevant = {c["metric"] for c in record["spec"]["conditions"]} - {_GOLD_FX_METRIC, "price_cny_per_gram"}
    values = {
        metric: {"value": row["value"], "unit": row["unit"]}
        for metric, row in other.items()
        if metric in relevant
        and isinstance(row, dict)
        and type(row.get("value")) in (int, float)
        and math.isfinite(row["value"])
        and isinstance(row.get("unit"), str)
        and not row.get("stale")
    }
    checked = validate_gold_reference_plan_observation(reference, at) if reference is not None else None
    if checked is not None:
        created = utc_time(record["created_at"])
        if created is None or any(utc_time(leg["observed_at"]) < created for leg in checked["legs"].values()):
            checked = None
    observed = dict(values)
    if checked is not None:
        observed[_GOLD_FX_METRIC] = {"value": checked["price"], "unit": "CNY/g"}
    if not check_conditions(record["spec"], observed):
        return None
    return {
        "evidence_mode": "futures_fx_reference" if checked else "market_review_conditions",
        "processed_at": at.isoformat(),
        "reference": checked,
        "other_observations": values,
    }


def _fx_trigger_receipt(store, record, trigger):
    payload = {
        "symbol": record["symbol"],
        "plan_id": record["plan_id"],
        "purpose": record["purpose"],
        "parent_decision_id": record["evidence_id"],
        "trigger": trigger,
    }
    fingerprint = digest(payload)
    return store.root / ".evidence/gold_reference_triggers" / (fingerprint + ".json"), payload


def _native_bank_observations(store, symbol, quote, *, now, evidence_mode):
    """Bind both sides and the midpoint to one time-ordered, approved quote."""
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.utils.market_observation import DEFAULT_QUOTE_MAX_AGE, utc_time

    required = {
        "source_id",
        "symbol",
        "currency",
        "unit",
        "bid",
        "ask",
        "observed_at",
        "received_at",
        "snapshot_sha256",
        "origin",
    }
    if (
        not isinstance(quote, dict)
        or quote.keys() != required
        or symbol.upper() != _BANK_GOLD_SYMBOL
        or quote["source_id"] != _BANK_GOLD_SOURCE
        or quote["symbol"] != _BANK_GOLD_SYMBOL
        or quote["currency"] != "CNY"
        or quote["unit"] != "g"
        or not isinstance(quote["snapshot_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", quote["snapshot_sha256"])
    ):
        raise ValueError("native_bank_quote_product_or_source_unverified")
    bid, ask = quote["bid"], quote["ask"]
    try:
        valid_prices = (
            type(bid) in (float, int)
            and type(ask) in (float, int)
            and math.isfinite(bid)
            and math.isfinite(ask)
            and 0 < bid <= ask
        )
    except OverflowError:
        valid_prices = False
    if not valid_prices:
        raise ValueError("native_bank_quote_requires_two_uncrossed_prices")
    observed = utc_time(quote["observed_at"]) if isinstance(quote["observed_at"], str) else None
    received = utc_time(quote["received_at"]) if isinstance(quote["received_at"], str) else None
    at = utc_time(now)
    if not observed or not received or not at or not observed <= received <= at:
        raise ValueError("native_bank_quote_clock_unverified")
    if at - observed > DEFAULT_QUOTE_MAX_AGE:
        raise NativeBankQuoteUnavailable("native_bank_quote_clock_unverified")

    if evidence_mode == "live":
        if quote["origin"] != "live" or not Eligibility(store.data_root).allows(
            "native_bank_quote:" + digest(quote), quote, "advice"
        ):
            raise NativeBankQuoteUnavailable("native_bank_quote_approval_missing")
    elif evidence_mode == "research":
        root = os.environ.get("INVEST_HOME")
        if (
            quote["origin"] != "archival"
            or os.environ.get("INVEST_TEST_ISOLATED") != "1"
            or not root
            or store.data_root.resolve() != Path(root).resolve()
        ):
            raise ValueError("native_bank_quote_research_scope_required")
    else:
        raise ValueError("native_bank_quote_evidence_mode_invalid")
    midpoint = float((Decimal(str(bid)) + Decimal(str(ask))) / 2)
    observation = {"value": midpoint, "unit": "CNY/g"}
    return {
        "quote_price": observation,
        "price_cny_per_gram": observation,
        "bank_bid": {"value": bid, "unit": "CNY/g"},
        "bank_ask": {"value": ask, "unit": "CNY/g"},
    }


def _next_bank_review_deadline(spec, quote):
    from openinvest.utils.market_observation import native_bank_posting_deadline

    return min(datetime.fromisoformat(spec["expires_at"]), native_bank_posting_deadline(quote["observed_at"]))


def _native_plan_condition_met(record, quote, observations, processed_at):
    spec = record["spec"]
    if spec.get("next_bank_posting") is not True:
        return check_conditions(spec, observations)
    from openinvest.calc.decision_clock import is_review_successor
    from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

    return is_review_successor(
        plan_created_at=utc_time(record["created_at"]),
        source_published_at=utc_time(quote["observed_at"]),
        system_visible_at=utc_time(quote["received_at"]),
        quote_expires_at=native_bank_posting_deadline(quote["observed_at"]),
        review_expires_at=utc_time(spec["expires_at"]),
        processed_at=utc_time(processed_at),
    )


def _newer_bank_replacement_observations(store, symbol, purpose, record, spec, evidence_id, old_quote, now):
    """A newer quote must belong to this exact, independently reviewed replacement."""
    from openinvest.core.decision_evidence import review_plan_parent_qualified
    from openinvest.core.committee.reasoning_quality import risk_plan_review_qualified
    from openinvest.utils.market_observation import utc_time

    if not re.fullmatch(r"[a-f0-9]{32}", evidence_id or ""):
        return None
    try:
        decision = read_sealed_record(
            store.root / ".evidence/decisions" / f"{evidence_id}.json", id_field="decision_id"
        )
        parent = decision["payload"]
        if parent["decision_id"] != evidence_id or parent["symbol"] != symbol:
            return None
        proposal = parent["validated_proposal"]
        field = _PLAN_FIELDS[purpose]
        proposed = proposal.get(field)
        if proposed is None:
            return None
        if (
            proposed.get("replaces_plan_id") != record["plan_id"]
            or validate_plan(proposed, now, symbol, purpose=purpose) != spec
        ):
            return None
        context_id = parent["context_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", context_id or ""):
            return None
        sealed = read_sealed_record(store.root / ".evidence/contexts" / f"{context_id}.json", id_field="context_id")
        context = sealed["payload"]
        inputs = context["inputs"]
        if (
            context["context_id"] != context_id
            or context["symbol"] != symbol
            or _notice_binding(record) not in inputs.get("source_plan_bindings", [])
        ):
            return None
        if not (
            review_plan_parent_qualified(proposal, purpose)
            or (purpose == "risk" and risk_plan_review_qualified(proposal, context))
        ):
            return None
        quote = inputs.get("native_bank_quote")
        if quote is None:
            return None
        if utc_time(quote["observed_at"]) <= utc_time(old_quote["observed_at"]):
            return None
        return _native_bank_observations(store, symbol, quote, now=context["prepared_at"], evidence_mode="live")
    except (FileNotFoundError, EvidenceUnavailable):
        return None


def _bank_replacement_already_met(store, symbol, purpose, record, spec, evidence_id, now):
    if (
        symbol.upper() != _BANK_GOLD_SYMBOL
        or record.get("state") != "triggered"
        or spec.get("next_bank_posting") is True
    ):
        # A quote that triggered the old plan precedes a newly registered next-posting plan.
        return False
    try:
        trigger = record["trigger_observation"]
        quote = trigger["quote"]
        processed = trigger.get("processed_at", record["changed_at"])
        prior = _native_bank_observations(store, symbol, quote, now=processed, evidence_mode=trigger["evidence_mode"])
        if not _native_plan_condition_met(record, quote, prior, processed):
            return False
    except NativeBankQuoteUnavailable:
        return False  # An unqualified historical trigger cannot restrict a newly supported plan.
    newer = _newer_bank_replacement_observations(store, symbol, purpose, record, spec, evidence_id, quote, now)
    return check_conditions(spec, newer if newer is not None else prior)


def _still_awaiting_reassessment(record, now):
    from zoneinfo import ZoneInfo
    from openinvest.utils.market_observation import utc_time

    if record.get("state") == "active":
        return True
    if record.get("state") == "triggered":
        quote = (record.get("trigger_observation") or {}).get("quote") or {}
        changed = utc_time(quote.get("observed_at"))
    else:
        changed = utc_time((record.get("spec") or {}).get("expires_at"))
    bank_zone = ZoneInfo("Asia/Taipei")
    return bool(changed and changed.astimezone(bank_zone).date() >= now.astimezone(bank_zone).date())


def _uses_scoped_risk_review(store, symbol, purpose, decision_id):
    if symbol != _BANK_GOLD_SYMBOL or purpose != "risk" or not re.fullmatch(r"[a-f0-9]{32}", decision_id or ""):
        return False
    try:
        envelope = read_sealed_record(
            store.root / ".evidence/decisions" / (decision_id + ".json"), id_field="decision_id"
        )
        review = envelope["payload"]["validated_proposal"].get("reasoning_review") or {}
        return "risk_plan_attestation" in review
    except FileNotFoundError:
        return False


def _gold_holder_plan_candidate(symbol, purpose, verdict):
    return (
        symbol == "GC=F"
        and purpose in ("review", "risk")
        and verdict.get("qualification_reason") == "account_execution_only"
    )


def _gold_holder_plan_parent(store, symbol, purpose, decision_id):
    if symbol != "GC=F" or not re.fullmatch(r"[a-f0-9]{32}", decision_id or ""):
        return False
    try:
        record = read_sealed_record(
            store.root / ".evidence/decisions" / (decision_id + ".json"), id_field="decision_id"
        )
        return _gold_holder_plan_candidate(symbol, purpose, record["payload"]["validated_proposal"])
    except FileNotFoundError:
        return False


def _verify_gold_holder_plan(store, record, parent, context):
    """Rebind the holder-only plan to the exact reviewed public-market proposal."""
    from openinvest.core.holder_direction import direction_projection, qualify_holder_direction

    proposal, inputs = parent["validated_proposal"], context["inputs"]
    raw = proposal.get("_raw_proposal") or {}
    field = _PLAN_FIELDS[record["purpose"]]
    authored = proposal[field]
    health = parent["input_health"]
    projection = direction_projection(proposal, personal_only=True)
    market = inputs.get("market_reference") or {}
    position = inputs.get("position_facts") or {}
    review = proposal.get("reasoning_review") or {}
    key = review.get("request_sha256")
    if (
        not projection
        or (proposal.get("holder_direction") or {}).get("basis") != "market_only_for_holder"
        or projection["context_id"] != context["context_id"]
        or record["execution_authorized"] is not False
        or (position.get("quantity") or {}).get("unit") != "g"
        or (position.get("quote") or {}).get("status") != "unknown"
        or (market.get("currency"), market.get("unit")) != ("USD", "oz")
        or position != health.get("position_facts")
        or market != health.get("market_reference")
        or inputs.get("ledger_evidence") != health.get("ledger_evidence")
        or type(raw.get("alloc_cny")) not in (int, float)
        or raw["alloc_cny"] != 0
        or authored != raw.get(field)
        or authored.get("change_reason") != record["change_reason"]
        or authored.keys() - {"conditions", "logic", "expires_at", "replaces_plan_id", "change_reason", "intent"}
        or authored.get("intent", "review_only") != "review_only"
        or any(set(row) != {"metric", "unit", "op", "value"} for row in authored["conditions"])
        or any(
            row["metric"] not in {"quote_price", _GOLD_FX_METRIC, _NAMED_GOLD_METRIC}
            for row in record["spec"]["conditions"]
        )
        or review.get("origin") != "backend_api"
        or not re.fullmatch(r"[a-f0-9]{64}", key or "")
    ):
        raise EvidenceUnavailable("gold_holder_public_plan_unqualified")
    before_account = {**proposal, "decision_status": proposal.get("before_account_gate")}
    if qualify_holder_direction(before_account, health) != projection:
        raise EvidenceUnavailable("gold_holder_public_direction_unverified")

    directory = store.root / ".evidence/reasoning"
    for folder in ("drafts", "receipts"):
        sealed = read_sealed_record(directory / folder / (key + ".json"))
        if folder == "drafts":
            request = sealed["payload"]["request"]
        else:
            receipt = sealed["payload"]
    if (
        request["request_sha256"] != key
        or digest({k: v for k, v in request.items() if k != "request_sha256"}) != key
        or receipt["request_sha256"] != key
        or receipt["state"] != "done"
        or receipt["review"] != {k: v for k, v in review.items() if k != "replayed"}
        or request["proposal"]["fields"] != proposal["_raw_proposal"]
        or any(
            request["sources"][name].get("value") != value
            for name, value in (
                ("analysis_context", context["context_id"]),
                ("position", position),
                ("market_reference", market),
            )
        )
    ):
        raise EvidenceUnavailable("gold_holder_review_evidence_unverified")
    if _uses_named_gold_close(record["spec"]):
        from openinvest.services.gold_named_review import validate_named_gold_close

        contract, named = record.get("named_gold_contract"), inputs.get("named_gold_close")
        if (
            not contract
            or not named
            or validate_named_gold_close(named, contract=contract, as_of=context["prepared_at"]) != named
            or request["sources"]["named_gold_close"].get("value") != named
        ):
            raise EvidenceUnavailable("named_gold_close_parent_unverified")


def _installed_replacement_retry(record, plan, evidence_id, symbol, purpose):
    if (
        not record.get("plan_id")
        or record.get("replaces_plan_id") != plan["replaces_plan_id"]
        or record.get("evidence_id") != evidence_id
        or record.get("change_reason") != plan.get("change_reason")
        or plan.get("purpose", purpose) != purpose
        or plan.get("plan_id") not in (None, record["plan_id"])
    ):
        return False
    try:
        created_at = datetime.fromisoformat(record["created_at"])
        spec = validate_plan(plan, created_at, symbol, purpose=purpose, _existing=True)
        return digest(spec) == digest(canonical_spec(record["spec"]))
    except EvidenceUnavailable:
        return False


def update_plan(
    store: MemoryStore,
    symbol: str,
    plan: Any = None,
    *,
    observations: dict | None = None,
    evidence_id: str = "",
    now=None,
    purpose="review",
    _native_bank_trigger=None,
    _gold_reference=None,
    _named_gold_close=None,
) -> dict:
    now = _now(now)
    key = _key(symbol, purpose)
    if plan is None and not store.state_get(key):
        return {}  # Absence is not a plan; do not manufacture empty state files.
    events = []
    scoped_risk = plan is not None and _uses_scoped_risk_review(store, symbol, purpose, evidence_id)
    gold_holder = plan is not None and _gold_holder_plan_parent(store, symbol, purpose, evidence_id)

    class UnchangedPlan(Exception):
        """Leave the locked state file untouched when rejecting or replaying a replacement."""

    def change(old):
        record = dict(old or {})
        alerts = list(record.get("alerts", []))

        def emit(kind, value):
            snapshot = json.loads(json.dumps(value))
            snapshot.pop("alerts", None)
            events.append((kind, snapshot))
            if kind != "created":
                alerts.append(
                    {
                        "id": uuid.uuid4().hex,
                        "kind": kind,
                        "plan_id": value.get("plan_id"),
                        "symbol": symbol,
                        "at": now.isoformat(),
                        "spec": value.get("spec"),
                    }
                )

        def finish(value):
            if value or alerts:
                value["alerts"] = alerts
            return value, value

        target = plan.get("replaces_plan_id") if isinstance(plan, dict) else None
        if target is not None and target != record.get("plan_id"):
            if _installed_replacement_retry(record, plan, evidence_id, symbol, purpose):
                raise UnchangedPlan(record)
            rejected = {**record, "last_error": "replacement_requires_old_plan_id_and_reason"}
            emit("replacement_rejected", rejected)
            raise UnchangedPlan(rejected)

        if record.get("state") == "active" and _unsupported_bank_plan_metric(
            symbol, (record.get("spec") or {}).get("conditions")
        ):
            record.update(
                state="retired_audit_only",
                changed_at=now.isoformat(),
                last_error=_BANK_GOLD_PLAN_METRIC_ERROR,
                first_error_at=now.isoformat(),
            )
            emit("invalid_plan", record)

        native_qualification = None
        if record and _native_bank_trigger and _native_bank_trigger["evidence_mode"] == "research":
            native_qualification = plan_qualification(store, symbol, record, purpose=purpose)
            if not native_qualification["allowed"] or native_qualification.get("parent_origin") != "synthetic":
                return finish(record)

        reference_trigger = None

        def condition_reached_at(expires_at):
            nonlocal reference_trigger
            if symbol.upper() != _BANK_GOLD_SYMBOL:
                if symbol == "GC=F" and (
                    record.get("review_scope") == _GOLD_HOLDER_MARKET
                    or _gold_holder_plan_parent(store, symbol, purpose, record.get("evidence_id"))
                ):
                    if (
                        record.get("review_scope") != _GOLD_HOLDER_MARKET
                        or now >= expires_at
                        or record.get("named_gold_contract") != _enabled_named_gold_contract(store)
                        or not _uses_named_gold_close(record["spec"])
                    ):
                        return None
                    # The continuous ticker and FX snapshot alone do not
                    # identify the same named contract and closing basis.
                    reference_trigger = _named_gold_trigger(record, _named_gold_close, now)
                    if (
                        reference_trigger is None
                        or not plan_qualification(store, symbol, record, purpose=purpose)["allowed"]
                    ):
                        return None
                    return now
                if _uses_fx_reference(record["spec"]):
                    if symbol.upper() != "GC=F" or now >= expires_at:
                        return None
                    reference_trigger = _fx_trigger_inputs(record, _gold_reference, observations or {}, now)
                    if (
                        reference_trigger is None
                        or not plan_qualification(store, symbol, record, purpose=purpose)["allowed"]
                    ):
                        return None
                    return now
                return now if now < expires_at and check_conditions(record["spec"], observations or {}) else None
            if _native_bank_trigger is None:
                return None
            quote = _native_bank_trigger["quote"]
            evidence_mode = _native_bank_trigger["evidence_mode"]
            if evidence_mode != "live" and now >= expires_at:
                return None
            native = _native_bank_observations(store, symbol, quote, now=now, evidence_mode=evidence_mode)
            if _native_bank_trigger.get("midpoint_cny_per_gram") != native["quote_price"]["value"]:
                raise ValueError("native_bank_trigger_midpoint_mismatch")
            from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

            created_at = utc_time(record.get("created_at"))
            received_at = utc_time(quote["received_at"])
            if not created_at or utc_time(quote["observed_at"]) < created_at or received_at >= expires_at:
                return None
            if evidence_mode == "live" and received_at >= native_bank_posting_deadline(quote["observed_at"]):
                return None
            if not _native_plan_condition_met(record, quote, native, now):
                return None
            if not (native_qualification or plan_qualification(store, symbol, record, purpose=purpose))["allowed"]:
                return None
            return received_at if evidence_mode == "live" else now

        if record and record.get("state") == "active":
            expires_at = datetime.fromisoformat(record["spec"]["expires_at"])
            reached_at = condition_reached_at(expires_at)
            if reached_at is not None:
                if symbol.upper() == _BANK_GOLD_SYMBOL:
                    trigger = dict(_native_bank_trigger)
                    if trigger["evidence_mode"] == "live":
                        trigger["processed_at"] = now.isoformat()
                    record["trigger_observation"] = trigger
                elif reference_trigger is not None:
                    from openinvest.core.decision_evidence import _write_once
                    from openinvest.core.evidence_eligibility import Eligibility

                    path, payload = _fx_trigger_receipt(store, record, reference_trigger)
                    if "gold_reference_trigger:" + path.stem in Eligibility(store.data_root).excluded_ids():
                        return finish(record)
                    if path.exists():
                        sealed = read_sealed_record(path)
                        if sealed.get("sha256") != path.stem or sealed.get("payload") != payload:
                            raise ValueError("gold_reference_trigger_receipt_mismatch")
                    else:
                        _write_once(path, payload)
                    record["trigger_observation"] = reference_trigger
                record.update(state="triggered", changed_at=reached_at.isoformat())
                emit("conditions_met", record)
            elif expires_at <= now:
                record.update(state="expired", changed_at=now.isoformat())
                emit("expired", record)
        if plan is not None:
            try:
                if not isinstance(plan, dict):
                    raise EvidenceUnavailable("review_plan must be an object")
                if plan.get("purpose", purpose) != purpose:
                    raise EvidenceUnavailable("plan_purpose_mismatch")
                if plan.get("plan_id") is not None and plan["plan_id"] != record.get("plan_id"):
                    raise EvidenceUnavailable("plan_id_not_owned_by_symbol_and_purpose")
                old_spec = record.get("spec") or {}
                same_parent_retry = bool(
                    record.get("plan_id")
                    and evidence_id == record.get("evidence_id")
                    and plan.get("logic", "all") == old_spec.get("logic", "all")
                    and all(plan.get(k) == old_spec.get(k) for k in ("conditions", "expires_at"))
                )
                spec = validate_plan(plan, now, symbol, purpose=purpose, _existing=same_parent_retry)
                named_parent = None
                if _uses_named_gold_close(spec):
                    if not gold_holder:
                        raise EvidenceUnavailable("named_gold_close_requires_reviewed_holder_plan")
                    named_parent = _named_gold_parent_observation(store, evidence_id)
                    if not named_parent or named_parent["symbol"] != _enabled_named_gold_contract(store):
                        raise EvidenceUnavailable("named_gold_close_parent_unverified")
            except EvidenceUnavailable as e:
                changed_error = record.get("last_error") != str(e)
                record["last_error"] = str(e)
                record.setdefault("first_error_at", now.isoformat())
                record.setdefault("changed_at", now.isoformat())
                if changed_error:
                    emit("invalid_plan", record)
                return finish(record)
            same = record.get("spec") and digest(spec) == digest(canonical_spec(record["spec"]))
            rejustified = bool(
                same
                and evidence_id
                and evidence_id != record.get("evidence_id")
                and plan.get("replaces_plan_id") == record.get("plan_id")
                and str(plan.get("change_reason") or "").strip()
            )
            if (
                same
                and symbol.upper() == _BANK_GOLD_SYMBOL
                and purpose == "review"
                and spec.get("next_bank_posting") is True
                and record.get("state") == "active"
                and plan_qualification(store, symbol, record, purpose=purpose)["allowed"]
            ):
                # The next eligible posting and its deadline are unchanged.
                # The fresh decision retains its own memo independently of the plan identity.
                raise UnchangedPlan(record)
            if record.get("plan_id") and not same:
                if (
                    plan.get("replaces_plan_id") != record["plan_id"]
                    or not str(plan.get("change_reason") or "").strip()
                ):
                    record["last_error"] = "replacement_requires_old_plan_id_and_reason"
                    if purpose != "reassessment" and not (
                        record.get("state") == "triggered"
                        and (
                            symbol.upper() == _BANK_GOLD_SYMBOL
                            or _uses_fx_reference(record.get("spec"))
                            or record.get("review_scope") == _GOLD_HOLDER_MARKET
                        )
                    ):
                        record["changed_at"] = now.isoformat()
                    record.setdefault("first_error_at", now.isoformat())
                    emit("replacement_rejected", record)
                    return finish(record)
            replacing = not same or rejustified
            if replacing and record.get("review_scope") == _GOLD_HOLDER_MARKET and not gold_holder:
                raise UnchangedPlan({**record, "last_error": "gold_holder_public_replacement_requires_review"})
            if (
                replacing
                and purpose == "reassessment"
                and record.get("plan_id")
                and _still_awaiting_reassessment(record, now)
            ):
                error = "reassessment_already_registered_for_bank_session"
                if record.get("last_error") != error:
                    record.update(last_error=error, first_error_at=now.isoformat())
                    emit("replacement_rejected", record)
                return finish(record)
            if replacing and _bank_replacement_already_met(store, symbol, purpose, record, spec, evidence_id, now):
                error = "native_bank_replacement_condition_already_met"
                if record.get("last_error") != error:
                    record.update(last_error=error, first_error_at=now.isoformat())
                    emit("replacement_rejected", record)
                return finish(record)
            if same:
                record.pop("last_error", None)
                record.pop("first_error_at", None)
            if replacing:
                if spec.get("next_bank_posting") is True:
                    from openinvest.services.native_bank_calendar import next_scheduled_bank_posting

                    window = next_scheduled_bank_posting(now)
                    if window is not None and datetime.fromisoformat(spec["expires_at"]) <= window.opens_at:
                        error = "next_bank_posting_expires_before_scheduled_window"
                        if record.get("last_error") != error:
                            record.update(last_error=error, first_error_at=now.isoformat())
                            record.setdefault("changed_at", now.isoformat())
                            emit("replacement_rejected" if record.get("plan_id") else "invalid_plan", record)
                        return finish(record)
                candidate = {
                    "symbol": symbol,
                    "purpose": purpose,
                    "plan_id": uuid.uuid4().hex,
                    "spec": spec,
                    "state": "active",
                    "created_at": now.isoformat(),
                    "changed_at": now.isoformat(),
                    "evidence_id": evidence_id,
                    "replaces_plan_id": record.get("plan_id"),
                    "change_reason": plan.get("change_reason"),
                    "execution_authorized": False,
                }
                if gold_holder:
                    candidate["review_scope"] = _GOLD_HOLDER_MARKET
                if named_parent is not None:
                    candidate["named_gold_contract"] = named_parent["symbol"]
                if (spec.get("next_bank_posting") is True or scoped_risk or gold_holder) and not plan_qualification(
                    store, symbol, candidate, purpose=purpose, _unpublished=True
                )["allowed"]:
                    error = (
                        "gold_holder_public_plan_unqualified"
                        if gold_holder
                        else "scoped_risk_parent_unqualified"
                        if scoped_risk
                        else "next_bank_posting_parent_unqualified"
                    )
                    if record.get("last_error") != error:
                        record.update(last_error=error, first_error_at=now.isoformat())
                        emit("replacement_rejected" if record.get("plan_id") else "invalid_plan", record)
                    return finish(record)
                from openinvest.core.decision_evidence import _write_once

                _write_once(
                    store.root / ".evidence/review_plans" / f"{candidate['plan_id']}.json", _plan_payload(candidate)
                )
                record = candidate
                emit("created", record)
        return finish(record)

    publication_lock = nullcontext()
    if (
        gold_holder
        or scoped_risk
        or (
            symbol.upper() == _BANK_GOLD_SYMBOL
            and purpose in ("review", "reassessment")
            and isinstance(plan, dict)
            and plan.get("next_bank_posting") is True
        )
    ):
        from openinvest.core.decision_evidence import _sequence_path
        from openinvest.core.memory_store import _file_lock

        publication_lock = _file_lock(_sequence_path(store.root, symbol))
    with publication_lock:
        try:
            result = store.state_update(key, change)
        except UnchangedPlan as unchanged:
            # MemoryStore writes even an unchanged return value. Abort within
            # its locked callback so rejection cannot create or advance a slot.
            result = unchanged.args[0]
    for kind, snapshot in events:
        append_jsonl(
            store.root / ".evidence/review_plan_events.jsonl",
            {
                "event": kind,
                "at": now.isoformat(),
                "symbol": symbol,
                "record": snapshot,
                "observations": observations or {},
                "execution_authorized": False,
            },
        )
    return result


def persist_decision_plans(store, symbol, verdict, decision_id):
    from openinvest.core.decision_evidence import review_plan_parent_qualified
    from openinvest.core.committee.reasoning_quality import risk_plan_review_candidate

    for purpose in plan_purposes(symbol):
        field = _PLAN_FIELDS[purpose]
        if verdict.get(field) is not None and (
            review_plan_parent_qualified(verdict, purpose)
            or _gold_holder_plan_candidate(symbol, purpose, verdict)
            or (symbol == _BANK_GOLD_SYMBOL and purpose == "risk" and risk_plan_review_candidate(verdict))
        ):
            verdict[field + "_state"] = update_plan(
                store, symbol, verdict[field], evidence_id=decision_id, purpose=purpose
            )


def plan_qualification(
    store: MemoryStore,
    symbol: str,
    record: dict,
    *,
    purpose="review",
    _seen=frozenset(),
    _audit=None,
    _unpublished=False,
) -> dict:
    """A conditional plan outlives the six-hour advice cache, not its evidence.

    Bind to its sealed, qualified parent proposal and exact purpose/spec. Price
    changes alone do not erase an existing trigger. Missing lineage stays audit
    only and cannot put an unverified old target back into a model's account facts.
    """
    from openinvest.core.decision_evidence import (
        bank_reassessment_direction_matches,
        review_plan_parent_qualified,
        code_version,
    )
    from openinvest.core.committee.reasoning_quality import risk_plan_review_candidate, risk_plan_review_qualified
    from openinvest.services.source_reporting import event_version_binding, reporting_views

    if _audit is None:
        _audit = {"memo": {}, "nodes": 0, "code_version": None}
    if "views" not in _audit:
        _audit["views"] = reporting_views()
    views = _audit["views"]
    try:
        plan_id = record.get("plan_id")
        if not re.fullmatch(r"[0-9a-f]{32}", plan_id or "") or plan_id in _seen or len(_seen) >= 128:
            raise EvidenceUnavailable("plan_lineage_missing_cyclic_or_too_deep")
        if _unsupported_bank_plan_metric(symbol, (record.get("spec") or {}).get("conditions")):
            raise EvidenceUnavailable(_BANK_GOLD_PLAN_METRIC_ERROR)
        research_trigger = False
        if (
            record.get("review_scope") == _GOLD_HOLDER_MARKET
            and record.get("named_gold_contract")
            and record.get("state") in ("triggered", "expired")
            and record["named_gold_contract"] != _enabled_named_gold_contract(store)
        ):
            raise EvidenceUnavailable("named_gold_contract_no_longer_configured")
        if record.get("review_scope") == _GOLD_HOLDER_MARKET and record.get("state") == "triggered":
            from openinvest.utils.market_observation import utc_time

            trigger = record.get("trigger_observation") or {}
            at = utc_time(trigger.get("processed_at"))
            if (
                not at
                or not _uses_named_gold_close(record.get("spec"))
                or not utc_time(record["created_at"]) < at < utc_time(record["spec"]["expires_at"])
                or utc_time(record["changed_at"]) != at
                or _named_gold_trigger(record, trigger.get("named_close"), at) != trigger
            ):
                raise EvidenceUnavailable("gold_holder_public_trigger_unverified")
            path, expected_receipt = _fx_trigger_receipt(store, record, trigger)
            sealed = read_sealed_record(path)
            if (
                sealed.get("sha256") != digest(expected_receipt)
                or sealed.get("payload") != expected_receipt
                or "gold_reference_trigger:" + path.stem in views.get(store.data_root).excluded_ids()
            ):
                raise EvidenceUnavailable("gold_holder_public_trigger_receipt_changed")
        elif _uses_fx_reference(record.get("spec")) and record.get("state") == "triggered":
            from openinvest.utils.market_observation import utc_time

            trigger = record["trigger_observation"]
            at = utc_time(trigger["processed_at"])
            path, expected_receipt = _fx_trigger_receipt(store, record, trigger)
            sealed = read_sealed_record(path)
            if (
                symbol.upper() != "GC=F"
                or not at
                or utc_time(record["changed_at"]) != at
                or not utc_time(record["created_at"]) <= at < utc_time(record["spec"]["expires_at"])
                or sealed.get("sha256") != digest(expected_receipt)
                or sealed.get("payload") != expected_receipt
                or "gold_reference_trigger:" + path.stem in views.get(store.data_root).excluded_ids()
                or _fx_trigger_inputs(record, trigger["reference"], trigger["other_observations"], at) != trigger
            ):
                raise EvidenceUnavailable("gold_reference_trigger_unverified")
        if symbol.upper() == _BANK_GOLD_SYMBOL and record.get("state") == "triggered":
            trigger = record.get("trigger_observation")
            if trigger is None:
                raise EvidenceUnavailable("native_bank_trigger_unverified")
            quote = trigger["quote"]
            # Legacy records only captured their scan time as changed_at.
            processed = trigger.get("processed_at", record["changed_at"])
            observed = _native_bank_observations(
                store, symbol, quote, now=processed, evidence_mode=trigger["evidence_mode"]
            )
            from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

            created_at = utc_time(record["created_at"])
            expires_at = utc_time(record["spec"]["expires_at"])
            reached_at = utc_time(record["changed_at"])
            if trigger["evidence_mode"] == "live" and utc_time(quote["received_at"]) >= native_bank_posting_deadline(
                quote["observed_at"]
            ):
                raise EvidenceUnavailable("native_bank_trigger_unverified")
            if (
                not created_at
                or utc_time(quote["observed_at"]) < created_at
                or not reached_at
                or not expires_at
                or reached_at >= expires_at
                or (
                    "processed_at" in trigger
                    and (trigger["evidence_mode"] != "live" or reached_at != utc_time(quote["received_at"]))
                )
                or trigger.get("midpoint_cny_per_gram") != observed["quote_price"]["value"]
                or not _native_plan_condition_met(record, quote, observed, processed)
            ):
                raise EvidenceUnavailable("native_bank_trigger_unverified")
            research_trigger = trigger["evidence_mode"] == "research"
        memo_key = (symbol, purpose, plan_id, digest(_plan_payload(record)), digest(record.get("trigger_observation")))
        if memo_key in _audit["memo"]:
            previous, result = _audit["memo"][memo_key]
            if previous.root == store.data_root.resolve() and views.is_current(previous):
                return result
        if _audit["nodes"] >= 128:
            raise EvidenceUnavailable("plan_lineage_node_limit")
        _audit["nodes"] += 1
        material = _plan_payload(record)
        gold_holder = record.get("review_scope") == _GOLD_HOLDER_MARKET
        if _unpublished:
            if record.get("state") != "active" or (
                not gold_holder and material["spec"].get("next_bank_posting") is not True and purpose != "risk"
            ):
                raise EvidenceUnavailable("invalid_unpublished_review_plan")
            plan_hash = digest(material)
        else:
            sealed_plan = read_sealed_record(
                store.root / ".evidence/review_plans" / f"{int(plan_id, 16):032x}.json", id_field="plan_id"
            )
            if sealed_plan["payload"] != material:
                raise EvidenceUnavailable("plan_identity_or_content_changed")
            plan_hash = sealed_plan["sha256"]
        ident = record.get("evidence_id")
        if not re.fullmatch(r"[0-9a-f]{32}", ident or ""):
            raise EvidenceUnavailable("parent_decision_missing")
        envelope = read_sealed_record(
            store.root / ".evidence/decisions" / f"{int(ident, 16):032x}.json", id_field="decision_id"
        )
        parent = envelope["payload"]
        if parent["symbol"] != symbol or parent.get("decision_id") != ident:
            raise EvidenceUnavailable("parent_decision_changed")
        if parent.get("origin") != "prospective" and not (
            parent.get("origin") == "synthetic" and os.getenv("INVEST_TEST_ISOLATED") == "1"
        ):
            raise EvidenceUnavailable("parent_is_not_a_prospective_decision")
        if research_trigger and parent.get("origin") != "synthetic":
            raise EvidenceUnavailable("native_bank_research_parent_unverified")
        proposal = parent["validated_proposal"]
        scoped_risk = symbol == _BANK_GOLD_SYMBOL and purpose == "risk" and risk_plan_review_candidate(proposal)
        if gold_holder != _gold_holder_plan_candidate(symbol, purpose, proposal):
            raise EvidenceUnavailable("gold_holder_public_plan_scope_mismatch")
        if not (scoped_risk or gold_holder or review_plan_parent_qualified(proposal, purpose)):
            raise EvidenceUnavailable("parent_proposal_unqualified")
        if record.get("purpose", "review") != purpose:
            raise EvidenceUnavailable("plan_purpose_mismatch")
        field = _PLAN_FIELDS[purpose]
        expected = validate_plan(
            proposal[field], datetime.fromisoformat(record["created_at"]), symbol, purpose=purpose, _existing=True
        )
        if digest(canonical_spec(record["spec"])) != digest(expected):
            raise EvidenceUnavailable("plan_spec_differs_from_parent_proposal")
        if proposal[field].get("replaces_plan_id") != record.get("replaces_plan_id"):
            raise EvidenceUnavailable("plan_replacement_differs_from_parent_proposal")
        if expected.get("next_bank_posting") is True:
            raw = proposal.get("_raw_proposal") or {}
            if record.get("execution_authorized") is not False:
                raise EvidenceUnavailable("bank_posting_review_cannot_authorize_execution")
            if purpose == "reassessment":
                if (
                    proposal.get("verdict") not in ("BUY", "ACCUMULATE", "TRIM", "SELL")
                    or not bank_reassessment_direction_matches(proposal, symbol)
                    or raw.get(field) != proposal[field]
                    or proposal[field].get("change_reason") != record.get("change_reason")
                    or proposal.get("alloc_cny") != 0
                ):
                    raise EvidenceUnavailable("reassessment_requires_reviewed_conditional_direction")
            elif (
                proposal.get("verdict") != "HOLD"
                or raw.get("verdict") != "HOLD"
                or (raw.get(field) or {}).get("next_bank_posting") is not True
            ):
                raise EvidenceUnavailable("next_bank_posting_requires_reviewed_hold")
            if _unpublished:
                from openinvest.core.decision_evidence import _read_order, _sequence_path

                head = _read_order(_sequence_path(store.root, symbol)).get("head") or {}
                if head.get("decision_id") != ident or head.get("eligible") is not True:
                    raise EvidenceUnavailable("next_bank_posting_parent_superseded")
        if _audit["code_version"] is None:
            _audit["code_version"] = code_version()
        if parent.get("code_version") != _audit["code_version"]:
            raise EvidenceUnavailable("parent_decision_version_requires_review")
        context_id = parent.get("context_id")
        if not re.fullmatch(r"[0-9a-f]{32}", context_id or ""):
            raise EvidenceUnavailable("parent_context_missing")
        context_envelope = read_sealed_record(
            store.root / ".evidence/contexts" / f"{int(context_id, 16):032x}.json", id_field="context_id"
        )
        context = context_envelope["payload"]
        if context["symbol"] != symbol or context.get("context_id") != context_id:
            raise EvidenceUnavailable("parent_context_changed")
        if gold_holder:
            _verify_gold_holder_plan(store, record, parent, context)
            if _unpublished:
                from openinvest.core.decision_evidence import _read_order, _sequence_path

                head = _read_order(_sequence_path(store.root, symbol)).get("head") or {}
                if head.get("decision_id") != ident or head.get("eligible") is not True:
                    raise EvidenceUnavailable("gold_holder_plan_parent_superseded")
        if scoped_risk:
            if (
                not risk_plan_review_qualified(proposal, context)
                or record.get("execution_authorized") is not False
                or proposal[field].get("change_reason") != record.get("change_reason")
                or proposal[field].get("replaces_plan_id") != record.get("replaces_plan_id")
            ):
                raise EvidenceUnavailable("scoped_risk_evidence_unqualified")
            if _unpublished:
                from openinvest.core.decision_evidence import _read_order, _sequence_path

                head = _read_order(_sequence_path(store.root, symbol)).get("head") or {}
                if head.get("decision_id") != ident:
                    raise EvidenceUnavailable("scoped_risk_parent_superseded")
        from openinvest.core.decision_evidence import _check_referenced_audits

        eligibility = views.get(store.data_root)
        if "referenced_audit_records" in context:
            _check_referenced_audits(
                store.data_root, context["referenced_audit_records"], policy=eligibility
            )
        elif context.get("source_event_versions") or context["inputs"].get("source_plan_refs"):
            raise EvidenceUnavailable("legacy_parent_audit_lineage_requires_review")
        excluded = eligibility.excluded_ids()
        if {"decision:" + ident, "context:" + context_id, "review_plan:" + str(record.get("plan_id"))} & excluded:
            raise EvidenceUnavailable("parent_evidence_revoked")
        inputs = context["inputs"]
        tape_id = inputs.get("native_bank_tape_id")
        if tape_id is not None or inputs.get("native_bank_tape_valid_until") is not None:
            # A plan may survive normal tape rotation. It still depends on the
            # cited historical tape's exact approval, including its ancestry.
            match = re.fullmatch(r"native_bank_tape:([a-f0-9]{64})", tape_id) if isinstance(tape_id, str) else None
            if (
                symbol.upper() != _BANK_GOLD_SYMBOL
                or not match
                or not eligibility.allows_digest(tape_id, match[1], "advice")
            ):
                raise EvidenceUnavailable("parent_native_bank_tape_unqualified")
        holiday_candidate = inputs.get("native_bank_holiday_candidate_id")
        if holiday_candidate is not None:
            from openinvest.services.native_bank_tape import historical_holiday_tape_qualified

            if not historical_holiday_tape_qualified(store, holiday_candidate, tape_id, as_of=context["prepared_at"]):
                raise EvidenceUnavailable("parent_native_bank_holiday_tape_unqualified")
        quote = inputs.get("native_bank_quote")
        if quote is not None:
            _native_bank_observations(store, symbol, quote, now=context["prepared_at"], evidence_mode="live")
        if inputs.get("native_bank_intraday_quotes") is not None:
            from openinvest.services.native_bank_capture import validate_published_bank_prefix

            validate_published_bank_prefix(store, inputs, as_of=context["prepared_at"])
        if set((inputs.get("ledger_evidence") or {}).get("parent_ids", [])) & excluded:
            raise EvidenceUnavailable("parent_account_observation_revoked")
        from openinvest.services.balance_observations import validate_parent_facts

        if not validate_parent_facts(store, context["inputs"].get("ledger_evidence") or {})["allowed"]:
            raise EvidenceUnavailable("parent_account_observation_fact_unverified")
        if not context.get("source_event_lineage_captured") or context["inputs"].get("prior_insights"):
            raise EvidenceUnavailable("parent_source_lineage_requires_review")
        if not context.get("source_plan_lineage_captured"):
            raise EvidenceUnavailable("parent_plan_lineage_requires_review")
        forecast = context["inputs"].get("historical_qualification") or {}
        if forecast.get("forecast_use_allowed") is True:
            from openinvest.services.historical_evidence import qualification

            if qualification(store.data_root) != forecast:
                raise EvidenceUnavailable("parent_forecast_qualification_changed")
        refs = context["inputs"].get("source_plan_refs", [])
        if not isinstance(refs, list) or len(refs) > 16:
            raise EvidenceUnavailable("invalid_parent_plan_refs")
        for ref in refs:
            ancestor_id = ref["plan_id"]
            if not re.fullmatch(r"[0-9a-f]{32}", ancestor_id or ""):
                raise EvidenceUnavailable("invalid_parent_plan_id")
            ancestor = read_sealed_record(
                store.root / ".evidence/review_plans" / f"{int(ancestor_id, 16):032x}.json", id_field="plan_id"
            )
            if ancestor["sha256"] != ref["artifact_sha256"]:
                raise EvidenceUnavailable("parent_plan_ref_changed")
            value = ancestor["payload"]
            if not plan_qualification(
                store, symbol, value, purpose=value["purpose"], _seen=_seen | {plan_id}, _audit=_audit
            )["allowed"]:
                raise EvidenceUnavailable("ancestor_plan_or_source_unqualified")
        versions = context.get("source_event_versions", {})
        if versions:
            from openinvest.db.event_store import EventStore

            database = EventStore(str(store.data_root / "db/events.db"), readonly=True)
            try:
                for eid, version in versions.items():
                    if not event_version_binding(database, eid, version, views=views)["allowed"]:
                        raise EvidenceUnavailable("parent_source_changed_or_revoked")
            finally:
                database.conn.close()
        result = {
            "allowed": True,
            "reason": "sealed_parent_plan_matches",
            "historical_condition_only": True,
            "parent_origin": parent["origin"],
            "artifact_sha256": plan_hash,
        }
        if scoped_risk:
            result["qualification_scope"] = "risk_plan_only"
        views.require_current(eligibility)
        _audit["memo"][memo_key] = (eligibility, result)
        return result
    except FileNotFoundError:
        return {
            "allowed": False,
            "reason": "plan_parent_or_source_qualification_unverified",
            "detail": "referenced_evidence_missing",
        }
    except EvidenceUnavailable as exc:
        return {"allowed": False, "reason": "plan_parent_or_source_qualification_unverified", "detail": str(exc)}


def archived_decision_plan_state(store, symbol, decision_id, purpose):
    """Read the state of this decision's plan without observing prices or advancing it."""
    record = store.state_get(_key(symbol, purpose))
    if record is None or record.get("evidence_id") != decision_id:
        return "no_matching_record"
    if record.get("symbol") != symbol or record.get("purpose") != purpose:
        return "unverified"
    state = record.get("state")
    if state in ("retired_audit_only", "expired", "triggered", "cancelled"):
        # An operational state is not an independently verified trigger or delivery receipt.
        return f"recorded_{state}"
    if state != "active":
        return "unverified"
    if not plan_qualification(store, symbol, record, purpose=purpose)["allowed"]:
        return "unverified"
    expires = datetime.fromisoformat(record["spec"]["expires_at"])
    return "expired" if expires <= datetime.now(timezone.utc) else "eligible_for_review"


def _include_parent_reasoning(reasoning, rendered):
    if not reasoning:
        return False
    if rendered is None:
        return True
    identity = (reasoning["decision_id"], digest(reasoning))
    if identity in rendered:
        return False
    rendered.add(identity)
    return True


def plan_brief(store: MemoryStore, symbol: str, *, purpose=None) -> str:
    if purpose is not None:
        return _plan_brief_for_purpose(store, symbol, purpose)
    rendered = set()
    briefs = [_plan_brief_for_purpose(store, symbol, slot, rendered) for slot in plan_purposes(symbol)]
    from openinvest.core.decision_evidence import latest_display_decision

    prior = latest_display_decision(store.root, symbol, for_continuation=True)
    if prior:
        visible = dict(prior)
        show_reasoning = _include_parent_reasoning(visible.get("historical_reasoning"), rendered)
        if not show_reasoning:
            visible.pop("historical_reasoning", None)
        briefs.append(
            "\n=== PREVIOUS COMMITTEE DIRECTION ===\n"
            + json.dumps(visible, ensure_ascii=False)
            + "\n上一轮记录仅用于说明建议是否改变。具体指出新证据、条件命中或原判断的错误。"
            "成交仅以已核实交易记录为准，不能把一次建议当作已交易或新增市场证据。"
            + (_HISTORICAL_REASONING_NOTE if show_reasoning else "")
        )
    result = PlanBrief(
        "\n".join(briefs),
        [ref for brief in briefs for ref in getattr(brief, "plan_refs", [])],
        [binding for brief in briefs for binding in getattr(brief, "plan_bindings", [])],
        [trigger for brief in briefs for trigger in getattr(brief, "bank_triggers", [])],
    )
    result.prior_decision_ref = prior
    return result


def _bank_plan_event_description(record):
    mode = (record.get("trigger_observation") or {}).get("evidence_mode")
    state = record.get("state")
    if state == "active":
        return {
            "bank_plan_event_status": "active_no_verified_trigger",
            "bank_plan_event_note": "计划仍在等待，未记录经核验的触发。新行情可用于本轮判断。",
        }
    if state == "triggered" and mode == "live":
        return {
            "bank_plan_event_status": "verified_live_posting_trigger",
            "bank_plan_event_note": "已核实实时报价触发。复核送达与成交需另有记录。",
        }
    if state == "triggered" and mode == "research":
        return {
            "bank_plan_event_status": "archival_research_trigger_only",
            "bank_plan_event_note": "归档证据仅在研究回放中触发。历史实时收件、送达及成交仍未证实。",
        }
    if state == "expired":
        return {"bank_plan_event_status": "expired_no_verified_trigger"}
    return {}


def _plan_brief_for_purpose(store, symbol, purpose, rendered=None):
    if not store.state_get(_key(symbol, purpose)):
        return ""
    record = update_plan(store, symbol, purpose=purpose)
    if not record:
        return ""
    qualification = plan_qualification(store, symbol, record, purpose=purpose)
    store.state_update(_key(symbol, purpose), lambda old: ({**old, "qualification": qualification}, None))
    record["qualification"] = qualification
    if not qualification["allowed"]:
        # Preserve the immutable target and its alerts for operator audit, but
        # expose only an identity/replacement reference, never its old price.
        return "\n=== REVIEW PLAN AUDIT ===\n[QUALITY_ALERT] " + json.dumps(
            {
                "purpose": purpose,
                "plan_id": record.get("plan_id"),
                "state": record.get("state"),
                "qualification": qualification,
                "instruction": "旧生成计划只供审计，不是用户止损线、等待理由或当前风险判断。新计划须重新论证。只有替换同用途计划时才引用该ID和理由。",
            },
            ensure_ascii=False,
        )
    visible = {k: v for k, v in record.items() if k != "alerts"}
    visible["source_type"] = "prior_generated_plan_not_a_user_instruction"
    if symbol.upper() == _BANK_GOLD_SYMBOL:
        visible.update(_bank_plan_event_description(record))
    if symbol.upper() == "GC=F":
        if record.get("review_scope") == _GOLD_HOLDER_MARKET:
            visible["scope_note"] = "此条件只用于内部市场复核，不是客户价线、订单或资金指令。"
            if record.get("named_gold_contract") and record["named_gold_contract"] == _enabled_named_gold_contract(
                store
            ):
                visible["market_observation_status"] = "仅在已封存的同一具名合约完成日收盘后复核。"
            else:
                visible["market_observation_status"] = (
                    "等待可核对的同口径期货证据。GC=F 未标明交割月，现有来源无法核对换月。"
                )
        if any(c["metric"] == "price_cny_per_gram" for c in record["spec"]["conditions"]):
            visible["unavailable_price_source"] = "原计划未区分银行价与换算参考价。缺对应银行牌价，无法核实该条件。"
        if _uses_fx_reference(record["spec"]):
            visible["reference_basis"] = "GC=F 的美元期货价与 USD/CNY 汇率换算为人民币/克，此条件仅作市场复核。"
    ref = {"plan_id": record["plan_id"], "artifact_sha256": qualification["artifact_sha256"]}
    if symbol in (_BANK_GOLD_SYMBOL, "GC=F"):
        from openinvest.core.decision_evidence import historical_native_reasoning

        reasoning = historical_native_reasoning(store.root, symbol, record.get("evidence_id"))
        if reasoning:
            ref["parent_reasoning_sha256"] = digest(reasoning)
            if _include_parent_reasoning(reasoning, rendered):
                visible["historical_parent_reasoning"] = reasoning
    if symbol.upper() == _BANK_GOLD_SYMBOL and purpose == "review":
        price_constraints = bank_opportunity_price_constraints(record["spec"])
        if price_constraints is not None:
            visible["condition_price_implications"] = price_constraints
    trigger = record.get("trigger_observation") or {}
    bank_triggers = []
    if (
        symbol.upper() == _BANK_GOLD_SYMBOL
        and record.get("state") == "triggered"
        and trigger.get("evidence_mode") == "live"
    ):
        bank_triggers.append({"plan_id": record["plan_id"], "quote": trigger["quote"]})
    return PlanBrief(
        "\n=== EXISTING REVIEW PLAN ===\n"
        + json.dumps(visible, ensure_ascii=False)
        + "\n先复核旧条件。更换同用途计划的条件时填写 replaces_plan_id 和 change_reason。新建其他用途的计划时编号填 null。触发只要求复核，不授权交易。"
        + (_HISTORICAL_REASONING_NOTE if "historical_parent_reasoning" in visible else ""),
        [ref],
        [_notice_binding(record)],
        bank_triggers,
    )


def observe_prepared_market(store: MemoryStore, symbol: str, frame, *, named_gold_close=None) -> dict | None:
    """Evaluate the existing plan before the new prompt can move its conditions."""
    if not any(store.state_get(_key(symbol, p)) for p in plan_purposes(symbol)):
        return
    if symbol.upper() == _BANK_GOLD_SYMBOL:
        quote = frame.attrs.get("native_bank_quote")
        if quote is not None and not frame.attrs.get("yf_fetch_failed"):
            try:
                observe_native_bank_quote(store, symbol, quote, queue=False)
            except NativeBankQuoteUnavailable as exc:
                log.info("review_plan_quote_unavailable", extra={"symbol": symbol, "reason": str(exc)})
                return {"status": "unavailable", "reason": str(exc)}
        return
    observation = frame.attrs.get("source_observation") or {}
    comparison = {"_named_gold_close": named_gold_close} if symbol == "GC=F" else {}
    if not frame.empty and not frame.attrs.get("yf_fetch_failed") and observation.get("quote_fresh") is True:
        observe_quote(store, symbol, float(frame["Close"].iloc[-1]), queue=False, **comparison)
    elif symbol.upper() == "GC=F":
        observe_quote(store, symbol, None, queue=False, **comparison)


def load_approved_native_bank_quote(store: MemoryStore, symbol: str, *, now, for_plan_review=False) -> dict:
    """Load an approved posting for live use or attest its earlier plan receipt."""
    from openinvest.utils.market_observation import native_bank_posting_deadline, utc_time

    path = store.data_root / "integrity" / "native-bank-quote.json"
    quote = json.loads(path.read_text(encoding="utf-8"))
    _native_bank_observations(store, symbol, quote, now=now, evidence_mode="live")
    try:
        deadline = native_bank_posting_deadline(quote["observed_at"])
    except ValueError as exc:
        # The observation timestamp is already validated; pre-opening/after-close
        # reference prices cannot be used as currently tradeable postings.
        raise NativeBankQuoteUnavailable(str(exc)) from exc
    cutoff = utc_time(quote["received_at"] if for_plan_review else now)
    if cutoff >= deadline:
        raise NativeBankQuoteUnavailable("native_bank_quote_live_window_ended")
    return quote


def observe_native_bank_quote(
    store: MemoryStore, symbol: str, quote: dict, *, now=None, queue=True, evidence_mode="live"
) -> dict:
    """Advance this bank's CNY/g conditions using its captured bid and ask.

    Pass both sides of the same quote with offset-aware observed and received
    timestamps. The live evidence record is keyed by native_bank_quote:
    followed by the canonical input digest.
    An archival replay uses its observation clock in an isolated account.
    """
    now = _now(now)
    observed = _native_bank_observations(store, symbol, quote, now=now, evidence_mode=evidence_mode)
    trigger = {
        "quote": dict(quote),
        "evidence_mode": evidence_mode,
        "midpoint_cny_per_gram": observed["quote_price"]["value"],
    }
    records = [
        update_plan(store, symbol, now=now, purpose=purpose, _native_bank_trigger=trigger)
        for purpose in plan_purposes(symbol)
    ]
    notice = queue_plan_reviews(store, symbol, records, now=now) if queue and evidence_mode == "live" else None
    record = next((record for record in records if record), {})
    return {**record, "notification_id": notice} if notice else record


def observe_quote(
    store: MemoryStore,
    symbol: str,
    price: float | None,
    *,
    now=None,
    queue=True,
    purpose=None,
    _gold_reference=_NOT_FETCHED,
    _named_gold_close=_NOT_FETCHED,
) -> dict:
    if purpose is None:
        captures = {}
        if symbol.upper() == "GC=F":
            scan_clock = now
            plans = [store.state_get(_key(symbol, p)) or {} for p in ("review", "risk")]
            _gold_reference = None
            if any(
                p.get("state") == "active"
                and p.get("review_scope") != _GOLD_HOLDER_MARKET
                and _uses_fx_reference(p.get("spec"))
                for p in plans
            ):
                _gold_reference, now = _capture_gold_reference(now)
            if _named_gold_close is _NOT_FETCHED and scan_clock is None:
                configured = _enabled_named_gold_contract(store)
                contracts = {
                    record["named_gold_contract"]
                    for record in plans
                    if record.get("state") == "active"
                    and configured
                    and record.get("named_gold_contract") == configured
                    and plan_qualification(store, symbol, record, purpose=record["purpose"])["allowed"]
                }
                if contracts:
                    from openinvest.services.gold_named_review import capture_named_gold_close

                    captures = {contract: capture_named_gold_close(contract) for contract in sorted(contracts)}
                    now = _now(scan_clock)
            elif isinstance(_named_gold_close, dict) and isinstance(_named_gold_close.get("symbol"), str):
                captures[_named_gold_close["symbol"]] = _named_gold_close
        records = []
        for slot in ("review", "risk"):
            current = store.state_get(_key(symbol, slot)) or {}
            records.append(
                observe_quote(
                    store,
                    symbol,
                    price,
                    now=now,
                    queue=False,
                    purpose=slot,
                    _gold_reference=_gold_reference,
                    _named_gold_close=captures.get(current.get("named_gold_contract")),
                )
            )
        primary, downside = records
        ident = queue_plan_reviews(store, symbol, [primary, downside], now=now) if queue else None
        record = primary or downside
        return {**record, "notification_id": ident} if ident else record
    current = store.state_get(_key(symbol, purpose))
    if not current or (
        price is None
        and (
            symbol.upper() != "GC=F"
            or not (_uses_fx_reference(current.get("spec")) or _uses_named_gold_close(current.get("spec")))
        )
    ):
        return {}
    if symbol.upper() == _BANK_GOLD_SYMBOL:
        return update_plan(store, symbol, now=now, purpose=purpose)  # Scalar prices can only advance expiry.
    unit = quote_unit(symbol)
    observations = {"quote_price": {"value": price, "unit": unit}} if unit and price is not None else {}
    needed = {c["metric"] for c in current.get("spec", {}).get("conditions", [])}
    if _named_gold_close is _NOT_FETCHED:
        _named_gold_close = None
        contract = current.get("named_gold_contract")
        if (
            now is None
            and symbol == "GC=F"
            and current.get("state") == "active"
            and contract
            and _NAMED_GOLD_METRIC in needed
            and contract == _enabled_named_gold_contract(store)
            and plan_qualification(store, symbol, current, purpose=purpose)["allowed"]
        ):
            from openinvest.services.gold_named_review import capture_named_gold_close

            _named_gold_close = capture_named_gold_close(contract)
    if _gold_reference is _NOT_FETCHED:
        _gold_reference = None
        if (
            symbol.upper() == "GC=F"
            and current.get("state") == "active"
            and current.get("review_scope") != _GOLD_HOLDER_MARKET
            and _GOLD_FX_METRIC in needed
        ):
            _gold_reference, now = _capture_gold_reference(now)
    if unit is None and "quote_price" in needed:
        if current.get("last_error") == f"native_quote_unit_unverified: {symbol}":
            return update_plan(store, symbol, observations={}, now=now, purpose=purpose)
        return update_plan(store, symbol, current["spec"], observations={}, now=now, purpose=purpose)

    def fresh(frame):
        return (
            not frame.empty
            and not frame.attrs.get("yf_fetch_failed")
            and (frame.attrs.get("source_observation") or {}).get("quote_fresh") is True
        )

    from openinvest.utils.exchange_fee import get_history_data
    from openinvest.utils.market_metrics import compute_metrics, METRICS_PERIOD

    if needed & {"rsi", "price_vs_ma20_pct", "price_vs_ma120_pct"}:
        frame = get_history_data(symbol, METRICS_PERIOD)
        if fresh(frame):
            m = compute_metrics(frame)
            if m.get("rsi14") is not None:
                observations["rsi"] = {"value": m["rsi14"], "unit": "points"}
            for ma in ("ma20", "ma120"):
                if m.get(ma) and m[ma] > 0:
                    observations[f"price_vs_{ma}_pct"] = {"value": (price / m[ma] - 1) * 100, "unit": "percent"}
    if "vix" in needed:
        frame = get_history_data("^VIX", "5d")
        if fresh(frame):
            observations["vix"] = {"value": float(frame["Close"].iloc[-1]), "unit": "points"}
    if "price_cny_per_gram" in needed and symbol == "GC=F":
        from openinvest.services.price_alerts import fetch_quote

        quote = fetch_quote(symbol, {"symbol": symbol, "proxy_kind": "gold_cny_per_gram", "cost_currency": "CNY"})
        if quote is not None and not quote.is_stale and not getattr(quote, "is_reference", False):
            observations["price_cny_per_gram"] = {"value": quote.price, "unit": "CNY/g"}
    record = update_plan(
        store,
        symbol,
        observations=observations,
        now=now,
        purpose=purpose,
        _gold_reference=_gold_reference,
        _named_gold_close=_named_gold_close,
    )
    ident = queue_plan_reviews(store, symbol, [record], now=now) if queue else None
    return {**record, "notification_id": ident} if ident else record


def _notice_binding(record):
    binding = {
        "plan_id": record["plan_id"],
        "state": record["state"],
        "purpose": record["purpose"],
        "parent_decision_id": record.get("evidence_id"),
        "artifact_sha256": digest(_plan_payload(record)),
    }
    if record.get("trigger_observation") is not None:
        binding["trigger_observation_sha256"] = digest(record["trigger_observation"])
    return binding
