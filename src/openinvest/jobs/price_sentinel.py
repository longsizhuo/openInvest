"""Observe price risk independently of investment verdicts.

Scan every five minutes across timezones and record per-asset coverage. Compare
continuous ten-minute moves with prior-session ATR; also compare current one-
and five-session returns with the asset's completed historical distribution.
The current session never enters its own reference distribution.

Detection persists an event and notification before any analysis is requested.
The delivery worker attempts channels separately, then dispatches follow-up
analysis. A failed, disabled or unknown delivery never counts as accepted and
never consumes a successful-delivery cooldown. Historical cooldown files are
not interpreted as proof of delivery. These observations are not forecasts or
trading permissions. Explicit user price lines remain separate from news RAG.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from openinvest.services.source_reporting import reporting_batch
from openinvest.services.analysis_targets import qualified_holdings as _qualified_holdings
from openinvest.jobs.sentinel_market_data import fetch_frames as _fetch_frames
from openinvest.utils.market_observation import DEFAULT_QUOTE_MAX_AGE, native_bank_posting_deadline

log = logging.getLogger(__name__)

_WINDOW_BARS = 2
_ALERT_COOLDOWN_MIN = 24 * 60
_ALERT_UP_RULES = ("price_above", "day_rise_pct")


def _detect_move(
    closes: List[float],
    atr_pct: Optional[float],
    mult: float,
) -> Optional[Dict[str, Any]]:
    """Compare a continuous ten-minute move against verified prior ATR.

    Missing or invalid ATR leaves this detector unavailable; a universal price
    percentage is not substituted. Longer-horizon observations and user lines
    are evaluated separately.
    """
    if len(closes) < _WINDOW_BARS + 1:
        return None
    prev, last = closes[-1 - _WINDOW_BARS], closes[-1]
    if not all(math.isfinite(v) and v > 0 for v in (prev, last)):
        return None
    move_pct = (last / prev - 1.0) * 100.0
    if atr_pct and math.isfinite(atr_pct) and atr_pct > 0:
        ratio: Optional[float] = abs(move_pct) / atr_pct
        if ratio < mult:
            return None
    else:
        # Unknown reference is a coverage gap, not a universal 1% market rule.
        return None
    return {
        "move_pct": move_pct,
        "ratio": ratio,
        "direction": "up" if move_pct > 0 else "down",
    }


class AlertObservations(list[str]):
    def __init__(self):
        super().__init__()
        self.coverage: dict[str, dict] = {}


def _alert_targets(*, store, symbol=None) -> list[dict]:
    from openinvest.core.portfolio_manager import PortfolioManager
    from openinvest.services.ledger_evidence import account_source_status
    from openinvest.utils.portfolio_summary import holding_source_grade

    strategy = store.read("strategy")
    if strategy is None:
        return []
    targets = [
        asset
        for asset in strategy.get("target_assets", [])
        if asset.get("alerts") and (symbol is None or asset["symbol"] == symbol)
    ]
    if not targets:
        return []
    portfolio = PortfolioManager(store=store)
    source = account_source_status(portfolio)
    return [
        {
            "symbol": asset["symbol"],
            "alerts": asset["alerts"],
            "holding": portfolio.holdings.find(asset["symbol"]),
            "ledger_domain": source.get("ledger_domain"),
            "cost_qualification": holding_source_grade(source, asset["symbol"]),
        }
        for asset in targets
    ]


def _queue_event(
    ms, event, *, key, followup_symbols=(), risk_alert=False, cooldown=None, now=None, valid_until=None
):
    from openinvest.db.event_store import EventStore
    from openinvest.services.event_notifier import send_event_alert_receipt
    from openinvest.services.notification_outbox import NotificationOutbox

    event = {**event, "event_id": hashlib.sha256(key.encode()).hexdigest()[:24]}
    from openinvest.services.analysis_targets import record_candidates
    from openinvest.core.config import load_config

    now = now or datetime.now(timezone.utc)
    candidate = event.get("analysis_candidate") or {}
    statuses = {
        symbol: ("authorized" if symbol in followup_symbols else "observation_only")
        for symbol in candidate.get("symbols", [])
    }
    box = NotificationOutbox(ms)
    record_candidates(
        box, event, statuses, now=now, recall_days=load_config(_force_reload=True).event.rag_window_days
    )
    from openinvest.services.source_reporting import record_backend_observation

    witness = record_backend_observation(
        ms.data_root,
        event,
        producer="openinvest.jobs.price_sentinel",
        inputs={
            "notification_key": key,
            "observation": event,
            "market_witness": event.get("_market_witness"),
        },
    )
    event = {**event, "_backend_observation_id": witness}
    receipt = send_event_alert_receipt(
        [event],
        notification_key=key,
        risk_alert=risk_alert,
        dispatch=False,
        store=ms,
        cooldown=cooldown,
        now=now,
        **(
            {"opportunity_review": True}
            if "proactive_opportunity_review" in event.get("entities", ())
            else {}
        ),
        followup={
            "symbols": list(followup_symbols),
            "event_ids": [event["event_id"]],
            **({"valid_until": valid_until} if valid_until is not None else {}),
            "severity_by_symbol": {
                symbol: {"low": 1, "mid": 2, "high": 3}.get(event.get("severity"), 0)
                for symbol in followup_symbols
            },
        }
        if followup_symbols
        else None,
    )
    # Retried detections index the original event already committed to the outbox.
    with box.connection() as db:
        saved = db.execute(
            "SELECT payload FROM notifications WHERE id=?", (receipt["notification_id"],)
        ).fetchone()
    if saved is None:
        raise RuntimeError("queued price event is missing its outbox receipt")
    from openinvest.services.source_reporting import event_payload

    event = json.loads(saved[0])["events"][0]
    database = EventStore(str(ms.data_root / "db/events.db"))
    try:
        existing = database.get_event(event["event_id"], purpose="audit")
        support = database._reporting_support(event["event_id"])
        indexed = (
            existing is not None
            and support
            and support.get("kind") == "backend_observation"
            and support.get("observation_id") == event.get("_backend_observation_id")
            and event_payload(existing) == event_payload(event)
        )
        if not indexed:
            database.upsert_event(event, embedding=None)
        receipt["event_index_status"] = "stored"
    finally:
        database.conn.close()
    return receipt


def _check_user_alerts(ms: Any, now: datetime, dry_run: bool, bank: bool | None = None) -> AlertObservations:
    """Persist explicit user-line detections; only accepted receipts consume cooldown."""
    from openinvest.core.config import load_config
    from openinvest.calc.position_scenarios import canonical_unit
    from openinvest.services.price_alerts import evaluate_bank_alerts, evaluate_symbol, fetch_quote
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    detected = AlertObservations()
    config = load_config(_force_reload=True).event
    signals_enabled = config.email_mode == "daily_and_signals"
    targets = _alert_targets(store=ms, symbol=_BANK_GOLD_SYMBOL if bank is True else None)
    for target in targets:
        sym = target["symbol"]
        if bank is False and sym.upper() == _BANK_GOLD_SYMBOL:
            continue
        configured_alerts = target.get("alerts") or {}
        if not configured_alerts:
            continue
        raw_bank, bank_tape = None, None
        if sym.upper() == _BANK_GOLD_SYMBOL:
            sym = _BANK_GOLD_SYMBOL
            quote, raw_bank, bank_tape, evaluated = evaluate_bank_alerts(
                ms,
                configured_alerts,
                target["holding"],
                cost_qualification=target.get("cost_qualification"),
                ledger_domain=target.get("ledger_domain"),
                now=now if bank is True else datetime.now(timezone.utc),
            )
            if quote is None:
                detected.coverage[sym] = {"status": "native_bank_user_price_line_unavailable"}
                continue
        else:
            from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS
            from openinvest.jobs.sentinel_market_data import transport_failure

            try:
                quote = fetch_quote(sym, target["holding"])
            except MARKET_TRANSPORT_ERRORS as exc:
                detected.coverage[sym] = transport_failure(sym, "user_price_line", exc)
                continue
        if bank is not True:
            now = datetime.now(timezone.utc)  # Evaluate against the real post-retrieval clock.
        if quote is None or quote.is_stale or not quote.price > 0:
            detected.coverage[sym] = {
                "status": "unavailable" if quote is None else "reference_only",
                "source_observation": getattr(quote, "source_observation", {}) or {},
            }
            continue
        source = getattr(quote, "source_observation", {}) or {}
        from openinvest.utils.market_observation import utc_time

        stamp = utc_time(getattr(quote, "observed_at", None) or source.get("quote_asof"))
        if (
            source.get("quote_fresh") is not True
            or getattr(quote, "is_reference", True)
            or stamp is None
            or not 0 <= (now - stamp).total_seconds() <= DEFAULT_QUOTE_MAX_AGE.total_seconds()
        ):
            detected.coverage[sym] = {"status": "reference_only", "source_observation": source}
            continue
        detected.coverage[sym] = {"status": "observed", "source_observation": source}
        received = utc_time(source.get("received_at"))
        native = (
            getattr(quote, "symbol", None) == sym
            and received is not None
            and stamp == utc_time(source.get("quote_asof"))
            and stamp <= received <= now
            and all(not source.get(k) or source[k] == sym for k in ("symbol", "provider_symbol"))
        )
        holding = target.get("holding") or {}
        cost_rule = "drawdown_from_cost_pct"
        if not raw_bank:
            unit = canonical_unit(getattr(quote, "unit", None))
            cost_unit_verified = (
                native
                and holding.get("symbol") == sym
                and unit is not None
                and unit == canonical_unit(holding.get("unit_label"))
            )
            evaluated = evaluate_symbol(
                sym,
                configured_alerts,
                target["holding"],
                price=quote.price,
                extra=quote.extra,
                last_updated=quote.last_updated,
                cost_qualification=target.get("cost_qualification") if cost_unit_verified else None,
                native_quote_qualified=True,
                quote_currency=quote.currency,
            )
        unavailable = [r["rule"] for r in evaluated if r.get("current") is None]
        if unavailable:
            detected.coverage[sym].update(status="partial_observation", unavailable_rules=unavailable)
        hits = [r for r in evaluated if r["breached"]]
        version = hashlib.sha256(json.dumps(configured_alerts, sort_keys=True).encode()).hexdigest()[:16]
        for hit in hits:
            rule = hit["rule"]
            slot = rule + ":" + version
            bar = hit.get("bar_date")
            cost_signal = rule == cost_rule
            price_signal = native and rule in _ALERT_UP_RULES
            cost_review = (
                signals_enabled
                and cost_signal
                and (not raw_bank or raw_bank["ask"] < float(holding["avg_cost"]))
            )
            price_review = signals_enabled and price_signal
            if raw_bank and cost_signal:
                # A later actionable buy-side relationship must not inherit an earlier risk-only receipt.
                slot += ":cost-opportunity" if cost_review else ":risk"
            domain = f"user-line:{sym}:{slot}"
            if dry_run:
                detected.append(f"{sym}:{rule}")
                continue
            key = f"user-line:{sym}:{slot}:{bar or (quote.last_updated if raw_bank else now.date().isoformat())}"
            basis = "参考估值（非银行报价）" if getattr(quote, "is_reference", False) else "观察价"
            event = {
                "one_line_claim": f"{sym} 触发用户报警线：{hit['text']}；现价 {quote.price:.2f} {quote.currency or ''}",
                "event_type": "price_alert",
                "stance": "opportunity" if rule in _ALERT_UP_RULES else "risk",
                "severity": "low",
                "affected_symbols": [sym],
                "entities": ["user_price_alert", sym.lower()],
                "ts": now.isoformat(),
            }
            event["one_line_claim"] = event["one_line_claim"].replace("；现价 ", "；" + basis + " ")
            event["one_line_claim"] += "; asof " + str(
                getattr(quote, "observed_at", None) or quote.last_updated or "unknown"
            )
            event["_market_witness"] = {
                "schema": "openinvest.market_witness.v1",
                "kind": "native_quote_alert",
                "price_basis": getattr(quote, "price_basis", "unverified"),
                "source_symbol": sym,
                "quote_fresh": True,
                "is_reference": False,
                "observation_asof": stamp.isoformat(),
                "quote_asof": stamp.isoformat(),
                "source_observation": source,
                "return_reference": None,
            }
            # evaluate_symbol already requires a qualified positive position, its
            # native currency and client cost for a cost-drawdown hit. Also bind
            # the scalar quote to the same symbol and quantity unit before making
            # any cost-review request. The existing user line keeps its notice ID.
            if raw_bank:
                claim = (
                    "触及用户持仓回撤提醒，按客户卖出对应的银行买入价核对"
                    if cost_signal
                    else "触及用户报价提醒，按银行双边挂牌中点核对：" + hit["text"]
                )
                event["one_line_claim"] = (
                    f"{sym} {claim}。Bank bid {raw_bank['bid']:.5f} CNY/g; "
                    f"bank ask {raw_bank['ask']:.5f} CNY/g; asof {quote.observed_at}"
                )
                event["_market_witness"] = {
                    "schema": "openinvest.market_witness.v1",
                    "kind": "native_bank_alert",
                    "rule": rule,
                    "source_symbol": sym,
                    "observation_asof": stamp.isoformat(),
                    "quote": raw_bank,
                }
                if bar and bank_tape:
                    event["_market_witness"]["tape_id"] = bank_tape
            if cost_review or price_review:
                event["entities"].append("proactive_opportunity_review")
                event["stance"] = "opportunity"
                if cost_review:
                    event["entities"].append("holding_cost_review")
                    event["one_line_claim"] += (
                        "。复核增持、维持及减少敞口。低于账面均价的成交才可能摊低均价，"
                        "加仓会扩大风险；净投入还取决于实际买卖价差、费用及此前卖出净额。"
                    )
                else:
                    event["one_line_claim"] += "。可复核涨势持续与回落的证据，再比较增持、维持及减仓。"
            # These user-line events have low severity. An email preference
            # alone cannot authorize a new model call.
            request_analysis = (
                (cost_signal or price_signal) and config.enabled and config.min_severity == "low"
            )
            event["analysis_candidate"] = {
                "symbols": [sym],
                "eligibility": "authorized" if request_analysis else "observation_only",
            }
            from openinvest.services.notification_outbox import NotificationOutbox

            # One sustained breach of the same user line keeps one pending
            # analysis. Other rules or a changed line get a separate cause.
            last = NotificationOutbox(ms).last_accepted(domain, bar=bar)
            if last is not None and (bar or now.timestamp() - last < _ALERT_COOLDOWN_MIN * 60):
                from openinvest.services.source_reporting import record_backend_observation
                from openinvest.core.evidence_eligibility import digest

                price = raw_bank["bid"] if raw_bank and cost_signal else quote.price
                point = {"symbol": sym, "rule": slot, "observation_asof": stamp.isoformat(), "price": price}
                record_backend_observation(
                    ms.data_root,
                    {**event, "event_id": digest(point)[:24]},
                    producer="openinvest.jobs.price_sentinel",
                    inputs={**point, "market_witness": event["_market_witness"]},
                )
                continue
            detected.append(f"{sym}:{rule}")
            _queue_event(
                ms,
                event,
                key=key,
                risk_alert=not (cost_review or price_review),
                **({"followup_symbols": [sym]} if request_analysis else {}),
                now=now,
                cooldown={"domain": domain, "bar": bar, "seconds": _ALERT_COOLDOWN_MIN * 60},
            )
    return detected


# ---------- 主流程 ----------


def _reference_owners(symbols, store):
    """Tracking references are risk information, never substitute target quotes."""
    from openinvest.services.symbol_map import TRACKING_WHITELIST, normalize_symbol

    strategy = store.read("strategy")
    declared = {
        str(r.get("symbol")): r.get("tracks", [])
        for r in (strategy.metadata.get("target_assets", []) if strategy else [])
    }
    owners = {}
    for symbol in symbols:
        extra = declared.get(symbol, [])
        if isinstance(extra, str):
            extra = [extra]
        references = {symbol} | set(TRACKING_WHITELIST.get(normalize_symbol(symbol), ())) | set(extra)
        for reference in references:
            owners.setdefault(reference, set()).add(symbol)
    return owners


def _daily_baseline(store, symbol, now, *, day=None, dry_run=False):
    """Only closes occurring after monitoring began can create a new alert."""
    from openinvest.utils.market_observation import utc_time

    def update(old):
        old = old or {}
        value = dict(old.get(symbol) or {"initialized_at": now.isoformat(), "last_completed_session": None})
        allowed = False
        if day and day.get("session_date"):
            label = day["session_date"]
            previous = value.get("last_completed_session")
            end, initial = utc_time(day.get("completed_at")), utc_time(value["initialized_at"])
            allowed = (
                day.get("status") == "observed"
                and end is not None
                and initial is not None
                and initial < end <= now
                and (previous is None or label >= previous)
            )
            if previous is None or label > previous:
                value["last_completed_session"] = label
        old[symbol] = value
        return old, allowed

    if dry_run:
        return update(store.state_get("price_sentinel_daily_baseline", {}))[1]
    return store.state_update("price_sentinel_daily_baseline", update)


def _session_moves(component, basis, asof):
    observations = component.get("risk_observations", {}).get("observations", [])
    for direction in ("down", "up"):

        def tail(row):
            return row if direction == "down" else row.get("upside", {})

        crossed = [row for row in observations if tail(row).get("breached")]
        if crossed:
            yield {
                "direction": direction,
                "basis": basis,
                "severity": "high"
                if any(tail(row)["historical_tail_rank"] <= 0.01 for row in crossed)
                else "mid",
                "observations": crossed,
                "price": component["price"],
                "source_asof": asof,
                "session_date": component.get("session_date"),
            }


def _below_native_cost(symbol, price, source, position):
    """A current native mark can motivate comparing alternatives, never determine size."""
    from openinvest.utils.quotes import _native_contract
    from openinvest.services.ledger_evidence import valuation_unit_mapping

    if not position or source.get("quote_fresh") is not True:
        return False
    row, grade = position
    if (
        grade.get("cost_basis") not in ("client_recorded", "client_observed_balance", "broker_recorded")
        or (grade.get("valuation_unit_mapping") or {}).get("qualified") is not True
        or not valuation_unit_mapping(row)[0]
    ):
        return False
    contract = _native_contract(source, symbol)
    cost = row.get("avg_cost")
    return bool(
        contract
        and contract[0] == row.get("cost_currency")
        and row.get("unit_label") in contract[2]
        and type(cost) in (int, float)
        and math.isfinite(cost)
        and 0 < price < cost
    )


def _review_price_witness(symbol, hit, source, now):
    from openinvest.services.symbol_map import canonical_symbol
    from openinvest.utils.market_observation import utc_time

    if (
        not source.get("provider_symbol")
        or canonical_symbol(source["provider_symbol"]) != canonical_symbol(symbol)
        or source.get("price_basis") not in ("adjusted_close", "raw_close")
        or source.get("fetch_status") not in ("ok", "cached")
    ):
        return False
    received, observed = utc_time(source.get("received_at")), utc_time(hit.get("source_asof"))
    if received is None or observed is None or not observed <= received <= now:
        return False
    if hit["basis"] == "completed_session_returns":
        ends = source.get("completion_ends") or {}
        return (
            source.get("daily_alert_eligible") is True
            and source.get("latest_price_observed") is True
            and source.get("history_basis_qualified") is True
            and isinstance(ends, dict)
            and utc_time(ends.get(hit.get("session_date"))) == observed
        )
    asof = utc_time(source.get("quote_asof"))
    return (
        source.get("quote_fresh") is True
        and source.get("interval_completed") is True
        and asof is not None
        and asof <= received
        and now - min(asof, observed) <= DEFAULT_QUOTE_MAX_AGE
    )


def _price_condition(hit):
    return {
        "basis": hit["basis"],
        "direction": hit["direction"],
        "severity": hit["severity"],
        "horizons": sorted({int(value["horizon_sessions"]) for value in hit.get("observations", [])}),
    }


def _stored_price_condition(payload, hit):
    value = (payload.get("cooldown") or {}).get("condition")
    if isinstance(value, dict):
        return value
    if hit["basis"] == "10_minute":
        return {**_price_condition(hit), "horizons": []}
    text = " ".join(event.get("one_line_claim", "") for event in payload.get("events", []))
    horizons = sorted({int(value) for value in re.findall(r"(\d+)交易日累计", text)})
    return {**_price_condition(hit), "horizons": horizons} if horizons else None


def _price_notice_identity(outbox, symbol, hit, period, now):
    """Retain legacy notice IDs, while a new horizon is a different condition."""
    import json
    from openinvest.core.evidence_eligibility import digest

    family = f"{hit['direction']}:{hit['basis']}:{hit['severity']}"
    legacy = f"market-observation:{symbol}:{family}"
    base_key = legacy + ":" + str(period)
    condition = _price_condition(hit)
    fingerprint = digest(condition)
    scope = legacy + ":condition:" + fingerprint
    with outbox.connection() as db:
        recent = db.execute(
            """SELECT payload FROM notifications WHERE created>=?
            AND (json_extract(payload,'$.cooldown.domain')=? OR json_extract(payload,'$.cooldown.family_domain')=?)
            ORDER BY created DESC""",
            (now.timestamp() - 86400, legacy, legacy),
        ).fetchall()
        for row in recent:
            payload = json.loads(row["payload"])
            if _stored_price_condition(payload, hit) == condition:
                scope = (payload.get("cooldown") or {}).get("domain") or scope
                break
        ident = hashlib.sha256((outbox.scope + ":" + base_key).encode()).hexdigest()
        old = db.execute("SELECT payload FROM notifications WHERE id=?", (ident,)).fetchone()
        if old:
            previous = _stored_price_condition(json.loads(old["payload"]), hit)
            if previous is not None and previous != condition:
                base_key += ":condition:" + fingerprint
    return base_key, {
        "domain": scope,
        "family_domain": legacy,
        "condition": condition,
        "condition_id": fingerprint,
    }


def _price_notice_in_delivery_cooldown(outbox, domain, now, seconds):
    accepted_at = outbox.last_accepted(domain)
    return accepted_at is not None and now.timestamp() - accepted_at < seconds


def _record_price_observation(store, symbol, hit, event):
    """Keep the observed fact even when delivery is cooling or unavailable."""
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.source_reporting import record_backend_observation

    point = {
        "symbol": symbol,
        "basis": hit["basis"],
        "price": hit["price"],
        "asof": hit["source_asof"],
        "condition": _price_condition(hit),
        "observations": hit.get("observations", []),
    }
    audit_event = {**event, "event_id": digest(point)[:24], "ts": hit["source_asof"]}
    return record_backend_observation(
        store.data_root,
        audit_event,
        producer="openinvest.jobs.price_sentinel",
        inputs={**point, "market_witness": event.get("_market_witness")},
    )


def _native_bank_moves(store, symbol, quote, now, policy):
    from openinvest.calc.bank_entry_evidence import bank_pullback_recovery
    from openinvest.calc.risk_observations import return_risk_observations
    from openinvest.core.committee_runner import load_committee_history
    from openinvest.utils.market_observation import utc_time

    tape = load_committee_history(symbol, "2y", store, fetch=None, as_of=now, include_live_quote=False)
    if tape.empty:
        return [], "approved_history_unavailable"
    observed = utc_time(quote["observed_at"])
    session = observed.astimezone(timezone(timedelta(hours=8))).date()
    prior = tape[tape.index.date < session]
    if prior.empty:
        return [], "insufficient_history"
    midpoint = (quote["bid"] + quote["ask"]) / 2
    risk = return_risk_observations(
        prior["Close"].tolist(),
        midpoint,
        tail_probability=policy.risk_tail_probability,
        minimum_samples=policy.risk_min_reference_samples,
        lookback=policy.risk_reference_sessions,
    )
    component = {"price": midpoint, "session_date": session.isoformat(), "risk_observations": risk}
    hits = list(_session_moves(component, "native_bank_return", observed.isoformat()))
    for hit in hits:
        hit["witness"] = {
            "schema": "openinvest.market_witness.v1",
            "kind": "native_bank_return",
            "source_symbol": symbol,
            "price_basis": "native_bank_bid_ask_midpoint",
            "observation_asof": observed.isoformat(),
            "quote": quote,
            "tape_id": tape.attrs["native_bank_tape_id"],
            "prior_max_session_date": prior.index[-1].date().isoformat(),
            "return_reference": hit["observations"],
        }
    completed = [
        row for row in tape.attrs["native_bank_completed_quotes"] if row["date"] < session.isoformat()
    ][-2:]
    recovery = bank_pullback_recovery(completed, quote)
    if recovery is not None:
        hits.append(
            {
                "direction": "up",
                "basis": "native_bank_pullback",
                "severity": "mid",
                "price": midpoint,
                "source_asof": observed.isoformat(),
                "session_date": session.isoformat(),
                "period": completed[-1]["date"],
                "observations": [],
                "recovery": recovery,
                "witness": {
                    "schema": "openinvest.market_witness.v1",
                    "kind": "native_bank_pullback",
                    "source_symbol": symbol,
                    "observation_asof": observed.isoformat(),
                    "quote": quote,
                    "tape_id": tape.attrs["native_bank_tape_id"],
                    "prior_completed": completed,
                },
            }
        )
    return hits, risk["status"]


def _same_bank_opportunity_queued(outbox, symbol, quote, now):
    """Reuse an already authorized opportunity on the exact same approved posting."""
    from openinvest.db.event_store import EventStore
    from openinvest.services.notification_outbox import _opportunity_event_bound

    with outbox.connection() as db:
        rows = db.execute(
            """SELECT n.id,n.payload FROM notifications n
            JOIN followups f ON f.notification_id=n.id
            WHERE n.expires>? AND f.status IN ('pending','preparing','dispatching','queued','unknown','verification_required')
              AND json_extract(n.payload, '$.events[0]._market_witness.quote.snapshot_sha256')=?
            """,
            (now.timestamp(), quote["snapshot_sha256"]),
        ).fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        followup = payload.get("followup") or {}
        valid_until = followup.get("valid_until")
        if (
            symbol not in followup.get("symbols", [])
            or type(valid_until) not in (int, float)
            or not now.timestamp() < valid_until
        ):
            continue
        event = payload["events"][0]
        witness = event.get("_market_witness") or {}
        if (
            event.get("stance") != "opportunity"
            or event.get("event_id") not in followup.get("event_ids", [])
            or witness.get("kind") not in ("native_bank_alert", "native_bank_return", "native_bank_pullback")
            or witness.get("quote") != quote
        ):
            continue
        path = outbox.store.data_root / "db/events.db"
        if not path.exists():
            continue
        database = EventStore(str(path), readonly=True)
        try:
            if _opportunity_event_bound(database, event, database.get_event(event["event_id"])):
                return row["id"]
        finally:
            database.conn.close()
    return False


def _queue_native_bank_hit(store, symbol, hit, *, policy, eligible, now):
    from openinvest.services.event_trigger import is_triggerable
    from openinvest.services.notification_outbox import NotificationOutbox

    down = hit["direction"] == "down"
    detail = "、".join(
        f"{row['horizon_sessions']}交易日变化 {row['return_pct']:+.2f}%" for row in hit["observations"]
    )
    quote = hit["witness"]["quote"]
    recovery = hit.get("recovery")
    if recovery:
        detail = (
            f"最近两条台银已核盘后挂牌中点从 {recovery['before_midpoint']:.2f} 降到 "
            f"{recovery['pullback_midpoint']:.2f} CNY/g，本次买入和卖出挂牌均高于最近完成盘"
        )
    else:
        detail = f"台银人民币黄金存摺盘后挂牌中点变化 {detail}，触及历史分布参考"
    event = {
        "one_line_claim": (
            f"{symbol} {detail}。"
            f"银行买入 {quote['bid']:.2f} CNY/g，银行卖出 {quote['ask']:.2f} CNY/g。"
            f"观察时点 {hit['source_asof']}。这是价格观察，后续方向仍待分析。"
        ),
        "event_type": "price_action",
        "stance": "risk" if down else "opportunity",
        "severity": hit["severity"],
        "affected_symbols": [symbol],
        "entities": ["price_observation", symbol.lower()],
        "ts": now.isoformat(),
        "_market_witness": hit["witness"],
    }
    if not down:
        event["entities"].append("proactive_opportunity_review")
    if recovery:
        event["entities"].append("bank_pullback_recovery")
        event["one_line_claim"] += " 同一期限的加仓、维持和减仓依据待复判。"
    authorized = policy.enabled and eligible and is_triggerable(event, {symbol.lower()}, policy.min_severity)
    followups = [symbol] if authorized else []
    event["analysis_candidate"] = {
        "symbols": [symbol],
        "authorized_symbols": followups,
        "eligibility": "authorized" if authorized else "observation_only",
    }
    _record_price_observation(store, symbol, hit, event)
    outbox = NotificationOutbox(store)
    if recovery and _same_bank_opportunity_queued(outbox, symbol, quote, now):
        return None
    key, cooldown = _price_notice_identity(outbox, symbol, hit, hit.get("period", hit["session_date"]), now)
    cooldown_seconds = policy.sentinel_cooldown_min * 60
    if _price_notice_in_delivery_cooldown(outbox, cooldown["domain"], now, cooldown_seconds):
        return None
    return _queue_event(
        store,
        event,
        key=key,
        followup_symbols=followups,
        risk_alert=down,
        now=now,
        cooldown={**cooldown, "seconds": cooldown_seconds},
    )


def observe_native_bank_market(store, symbol, quote, *, now, policy, owned, eligible, dry_run=False):
    """Process qualified price observations before the private cost review."""
    from openinvest.services.analysis_dispatch import current_targets
    from openinvest.services.bank_cost_opportunity import observe_bank_cost

    coverage = {"status": "observed", "observed_at": quote["observed_at"]}
    queued, accepted = [], []
    detected = False
    if now >= native_bank_posting_deadline(quote["observed_at"]):
        coverage["status"] = "native_bank_quote_live_window_ended"
        return coverage, detected, queued, accepted

    hits, reference = _native_bank_moves(store, symbol, quote, now, policy)
    coverage["return_reference"] = reference
    detected = bool(hits)
    if owned and not dry_run:
        for hit in hits:
            receipt = _queue_native_bank_hit(store, symbol, hit, policy=policy, eligible=eligible, now=now)
            if receipt is None:
                continue
            if receipt["accepted"]:
                accepted.append(symbol)
            else:
                queued.append(receipt["notification_id"])

    if owned and not dry_run and policy.enabled and store.read("strategy") is not None:
        if symbol in current_targets(store):
            ident = observe_bank_cost(
                store, symbol, quote, now=now, same_quote_review=_same_bank_opportunity_queued
            )
            if ident:
                queued.append(ident)
    return coverage, detected, queued, accepted


def _gold_reference_hits(store, frame, holding, policy, *, dry_run):
    from openinvest.services.gold_reference_returns import FX, GOLD, reference_component
    from openinvest.utils.exchange_fee import get_history_data
    from openinvest.utils.quotes import get_quote

    from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS
    from openinvest.jobs.sentinel_market_data import transport_failure

    try:
        foreign = get_history_data(FX, "2y")
        quote = get_quote(holding)
    except MARKET_TRANSPORT_ERRORS as exc:
        return [], transport_failure(GOLD, "futures_fx_reference", exc), datetime.now(timezone.utc)
    now = datetime.now(timezone.utc)
    component, witness = reference_component(frame, foreign, quote, policy, now)
    if component is None:
        return [], {"status": "aligned_reference_unavailable", "intraday_10_minute": "unknown"}, now
    coverage = {
        "status": component["risk_observations"]["status"],
        "basis": "futures_fx_reference",
        "intraday_10_minute": "unknown",
        "paired_prior_count": component["paired_prior_count"],
        "current_contiguous_prior_count": component["current_contiguous_prior_count"],
    }
    if component["completed_at"] is not None and not _daily_baseline(
        store, f"{GOLD}:futures_fx_reference", now, day=component, dry_run=dry_run
    ):
        return [], coverage, now
    hits = [
        {**hit, "witness": witness, "valid_until": component["valid_until"]}
        for hit in _session_moves(component, "futures_fx_reference_returns", component["source_asof"])
    ]
    return hits, coverage, now


def _queue_gold_reference_hit(store, symbol, hit, *, authorized, now):
    direction = hit["direction"]
    detail = "；".join(
        f"{row['horizon_sessions']}交易日累计 {row['return_pct']:+.2f}%" for row in hit["observations"]
    )
    event = {
        "one_line_claim": (
            f"{symbol} COMEX期货与美元兑人民币汇率的合成参考：{detail}，触及共同交易日历史分布参考。"
            f"换算参考 {hit['price']:.4f} CNY/g；asof {hit['source_asof']}。非银行牌价，成交价未知。"
        ),
        "event_type": "price_action",
        "stance": "opportunity" if direction == "up" else "risk",
        "severity": hit["severity"],
        "affected_symbols": [symbol],
        "entities": ["price_observation", "futures_fx_reference"],
        "ts": now.isoformat(),
        "_market_witness": hit["witness"],
        "analysis_candidate": {
            "symbols": [symbol],
            "authorized_symbols": [symbol] if authorized else [],
            "eligibility": "authorized" if authorized else "observation_only",
        },
    }
    _record_price_observation(store, symbol, hit, event)
    if not authorized:
        return None
    key = f"futures-fx-observation:{symbol}:{hit['session_date']}:{direction}"
    return _queue_event(
        store, event, key=key, followup_symbols=[symbol], now=now, valid_until=hit["valid_until"]
    )


def _advance_saved_plans(store, symbol, now):
    from openinvest.services.review_plans import plan_purposes, queue_plan_reviews, update_plan

    plans = [update_plan(store, symbol, now=now, purpose=purpose) for purpose in plan_purposes(symbol)]
    return queue_plan_reviews(store, symbol, plans, now=now)


def _observe_bank_symbol(store, symbol, *, policy, owned, eligible, dry_run):
    from openinvest.core.memory_store import _file_lock
    from openinvest.services.review_plans import (
        NativeBankQuoteUnavailable,
        load_approved_native_bank_quote,
        observe_native_bank_quote,
    )

    lock = nullcontext() if dry_run else _file_lock(store.data_root / "integrity/native-bank-quote.json")
    queued = []
    with lock:
        now = datetime.now(timezone.utc)
        lines = _check_user_alerts(store, now, dry_run, True)
        try:
            quote = load_approved_native_bank_quote(store, symbol, now=now, for_plan_review=True)
        except (FileNotFoundError, NativeBankQuoteUnavailable) as exc:
            reason = "not_published" if isinstance(exc, FileNotFoundError) else str(exc)
            log.info("bank_quote_unavailable", extra={"symbol": symbol, "reason": reason})
            if owned and not dry_run:
                notice = _advance_saved_plans(store, symbol, now)
                if notice:
                    queued.append(notice)
            return {"status": "native_bank_quote_unavailable", "reason": reason}, False, queued, [], lines
        if owned and not dry_run:
            plan = observe_native_bank_quote(store, symbol, quote, now=now)
            if plan.get("notification_id"):
                queued.append(plan["notification_id"])
        coverage, detected, market_notices, accepted = observe_native_bank_market(
            store,
            symbol,
            quote,
            now=now,
            policy=policy,
            owned=owned,
            eligible=eligible,
            dry_run=dry_run,
        )
        return coverage, detected, queued + market_notices, accepted, lines


@reporting_batch()
def run(dry_run: Optional[bool] = None) -> Dict[str, Any]:
    from openinvest.core.config import load_config
    from openinvest.core.memory_store import MemoryStore
    from openinvest.jobs.event_watch import _load_user_context
    from openinvest.services.review_plans import (
        _BANK_GOLD_SYMBOL,
        observe_quote,
        quote_unit,
    )

    if dry_run is None:
        dry_run = os.getenv("INVEST_SENTINEL_DRY_RUN", "").lower() in ("1", "true")
    cfg = load_config(_force_reload=True)
    if not cfg.event.sentinel_enabled:
        return {"status": "disabled", "checked": 0, "alerted": 0}
    ctx = _load_user_context()
    if ctx.get("status") == "uninitialized":
        return {"status": "uninitialized", "checked": 0, "alerted": 0}
    symbols = list(dict.fromkeys([*ctx["holdings"], *ctx["watching"]]))
    ms = MemoryStore()
    now = datetime.now(timezone.utc)
    coverage = {}
    detected = []
    accepted = []
    queued = []

    def observe_generated_plan(symbol, price, at):
        if dry_run or symbol not in symbols or (price is None and symbol.upper() != "GC=F"):
            return
        # A GC=F reference can acquire both of its own legs even if the 5m frame failed.
        result = observe_quote(ms, symbol, price, now=None if symbol.upper() == "GC=F" else at)
        if result and result.get("notification_id"):
            queued.append(result["notification_id"])

    user_lines = _check_user_alerts(ms, now, dry_run, False)
    owners = _reference_owners(symbols, ms)
    held = None
    strategy = ms.read("strategy")
    include_held = bool(strategy and strategy.metadata.get("analyze_held_positions") is True)
    for sym in owners:
        _daily_baseline(ms, sym, now, dry_run=dry_run)
        if sym.upper() == _BANK_GOLD_SYMBOL:
            if include_held and held is None:
                held = _qualified_holdings(ms)
            eligible = sym in ctx["watching"] or (include_held and sym in (held or {}))
            coverage[sym], hit, notices, delivered, lines = _observe_bank_symbol(
                ms,
                sym,
                policy=cfg.event,
                owned=sym in symbols,
                eligible=eligible,
                dry_run=dry_run,
            )
            if hit:
                detected.append(sym)
            queued.extend(notices)
            accepted.extend(delivered)
            user_lines.extend(lines)
            user_lines.coverage.update(lines.coverage)
            continue
        if not dry_run and sym in symbols:
            notice = _advance_saved_plans(ms, sym, now)
            if notice:
                queued.append(notice)
        frames = _fetch_frames(sym)
        if frames is None:
            coverage[sym] = {"status": "fetch_failed_or_unsupported"}
            observe_generated_plan(sym, None, now)
            continue
        now = datetime.now(timezone.utc)
        intra = frames["intraday"]
        day = frames.get("daily") or {"status": "unavailable", "risk_observations": {"observations": []}}
        if (
            intra.get("last_bar_utc") is not None
            and (now - intra["last_bar_utc"]).total_seconds() > DEFAULT_QUOTE_MAX_AGE.total_seconds()
        ):
            intra = {
                **intra,
                "status": "stale",
                "source_observation": {**intra.get("source_observation", {}), "quote_fresh": False},
            }
        observed = intra.get("status") == "observed"
        coverage[sym] = {
            "status": "observed"
            if observed
            else "observed_reference"
            if day.get("status") == "observed"
            else "stale_session_unverified"
            if intra.get("status") == "stale"
            else "coverage_unknown",
            "intraday": {
                "status": intra["status"],
                **({"error": intra["error"]} if "error" in intra else {}),
                "last_bar": intra["last_bar_utc"].isoformat() if intra.get("last_bar_utc") else None,
                "source_observation": intra.get("source_observation", {}),
            },
            "daily": {
                "status": day["status"],
                **({"error": day["error"]} if "error" in day else {}),
                "session_date": day.get("session_date"),
                "completed_at": day.get("completed_at"),
                "source_observation": day.get("source_observation", {}),
            },
            "return_reference": intra.get("risk_observations", {}).get("status", "not_available"),
        }
        quote_eligible = intra.get("source_observation", {}).get("quote_fresh") is True
        observe_generated_plan(sym, intra["price"] if observed and quote_eligible else None, now)
        hits = []
        vertical = (
            _detect_move(intra.get("closes", []), intra.get("atr_pct"), cfg.event.sentinel_atr_mult)
            if observed
            else None
        )
        if vertical:
            hits.append(
                {
                    **vertical,
                    "basis": "10_minute",
                    "severity": "high"
                    if vertical.get("ratio") is not None and vertical["ratio"] >= 1.5
                    else "mid",
                    "price": intra["price"],
                    "source_asof": intra["last_bar_utc"].isoformat(),
                    "session_date": intra.get("session_date"),
                }
            )
        if observed:
            hits.extend(_session_moves(intra, "prior_session_returns", intra["last_bar_utc"].isoformat()))
        if _daily_baseline(ms, sym, now, day=day, dry_run=dry_run):
            hits.extend(_session_moves(day, "completed_session_returns", day["completed_at"]))
        usd_causes = set()
        for hit in hits:
            direction = hit["direction"]
            detected.append(sym)
            if dry_run:
                continue
            session = hit.get("session_date") or now.date().isoformat()
            period = (
                session
                if hit["basis"] in ("prior_session_returns", "completed_session_returns")
                else str(int(now.timestamp() // max(1, cfg.event.sentinel_cooldown_min * 60)))
            )
            if hit["basis"] == "10_minute":
                detail = f"10分钟变化 {hit['move_pct']:+.2f}%"
            else:
                side = "上侧" if direction == "up" else "下侧"
                detail = "；".join(
                    f"{o['horizon_sessions']}交易日累计 {o['return_pct']:+.2f}%（此前历史{side}参考 "
                    f"{(o['upside'] if direction == 'up' else o)['threshold_pct']:.2f}%，n={o['sample_count']}）"
                    for o in hit["observations"]
                )
            event = {
                "one_line_claim": f"{sym} {detail}；观察价 {hit['price']:.4f} {quote_unit(sym) or 'unit_unverified'}；asof {hit['source_asof']}。这是已观察变化，不代表后续涨跌预测或交易指令。",
                "event_type": "price_action",
                "stance": "risk" if direction == "down" else "opportunity",
                "severity": hit["severity"],
                "affected_symbols": [sym],
                "entities": ["price_observation", sym.lower()],
                "ts": now.isoformat(),
            }
            affected = sorted(owners[sym])
            if any(target != sym for target in affected):
                event["one_line_claim"] += (
                    f" 关联资产：{'、'.join(affected)}；这是跟踪参考的变化，不是这些资产的报价，也不保证同幅变动。"
                )
            event["affected_symbols"] = list(dict.fromkeys([sym, *affected]))
            if sym == "GC=F":
                event["one_line_claim"] += (
                    " 连续期货是风险参考，不是银行积存金或伦敦现货报价；换月与渠道基差未核验。"
                )
            component = day if hit["basis"] == "completed_session_returns" else intra
            source = component.get("source_observation", {}) or {}
            if affected == [sym] and _review_price_witness(sym, hit, source, now):
                tracked = sym in ctx["watching"]
                signals_enabled = cfg.event.email_mode == "daily_and_signals"
                if held is None and sym in ctx["holdings"] and (signals_enabled or not tracked):
                    held = _qualified_holdings(ms)
                position = (held or {}).get(sym)
                if direction == "up" and (tracked or position):
                    event["entities"].append("proactive_opportunity_review")
                    event["one_line_claim"] += " 可复核涨势延续及回落的证据，比较增持、维持和降低敞口。"
                    if not tracked and not include_held:
                        event["one_line_claim"] += " 可人工复核；自动分析需在策略中授权。"
                if (
                    signals_enabled
                    and hit["basis"] != "completed_session_returns"
                    and _below_native_cost(sym, hit["price"], source, position)
                ):
                    event["entities"].append("holding_cost_review")
                    event["one_line_claim"] += (
                        " 可复核按当前同单位报价增持是否摊低账面均价，并核对可用资金、"
                        "风险预算、价差及费用。增持会扩大敞口，余仓均价与历史净投入分别计算。"
                    )
            event["_market_witness"] = {
                "schema": "openinvest.market_witness.v1",
                "kind": "completed_session_return"
                if hit["basis"] == "completed_session_returns"
                else "intraday_price_observation",
                "source_symbol": sym,
                "price_basis": source.get("price_basis", "unverified"),
                "observation_asof": hit["source_asof"],
                "quote_asof": source.get("quote_asof"),
                "quote_fresh": source.get("quote_fresh") is True,
                "is_reference": source.get("quote_fresh") is not True,
                "source_observation": source,
                "return_reference": component.get("return_reference"),
            }
            if include_held and held is None:
                held = _qualified_holdings(ms)
            eligible = set(ctx["watching"])
            if include_held:
                eligible.update(held or {})
            from openinvest.services.event_trigger import is_triggerable

            authorized = cfg.event.enabled and is_triggerable(
                event, {s.lower() for s in eligible}, cfg.event.min_severity
            )
            followups = [s for s in affected if s in eligible] if authorized else []
            event["analysis_candidate"] = {
                "symbols": affected,
                "authorized_symbols": followups,
                "eligibility": "authorized" if followups else "observation_only",
            }
            _record_price_observation(ms, sym, hit, event)
            from openinvest.services.notification_outbox import NotificationOutbox

            box = NotificationOutbox(ms)
            key, cooldown = _price_notice_identity(box, sym, hit, period, now)
            domain = cooldown["domain"]
            cooldown_seconds = cfg.event.sentinel_cooldown_min * 60
            covered = (
                sym == "GC=F"
                and sym in followups
                and hit.get("observations")
                and _review_price_witness(sym, hit, source, now)
            )
            if _price_notice_in_delivery_cooldown(box, domain, now, cooldown_seconds):
                if covered:
                    usd_causes.update(
                        (hit.get("session_date"), direction, row["horizon_sessions"])
                        for row in hit["observations"]
                    )
                continue
            receipt = _queue_event(
                ms,
                event,
                key=key,
                followup_symbols=followups,
                risk_alert=direction == "down",
                now=now,
                cooldown={**cooldown, "seconds": cooldown_seconds},
            )
            if covered:
                usd_causes.update(
                    (hit.get("session_date"), direction, row["horizon_sessions"])
                    for row in hit["observations"]
                )
            if not receipt["accepted"]:
                queued.append(receipt["notification_id"])
            else:
                accepted.append(sym)
        if sym == "GC=F" and sym in symbols:
            from openinvest.services.gold_reference_returns import reference_holding

            if held is None:
                held = _qualified_holdings(ms)
            holding = reference_holding(ms, held)
            if holding is None:
                continue
            compound, reference_coverage, now = _gold_reference_hits(
                ms, frames.get("daily_frame"), holding, cfg.event, dry_run=dry_run
            )
            coverage[sym]["futures_fx_reference"] = reference_coverage
            for hit in compound:
                detected.append(sym)
                if dry_run:
                    continue
                eligible = sym in ctx["watching"] or include_held
                duplicates = all(
                    (hit["session_date"], hit["direction"], row["horizon_sessions"]) in usd_causes
                    for row in hit["observations"]
                )
                from openinvest.services.event_trigger import is_triggerable

                allowed = (
                    cfg.event.enabled
                    and eligible
                    and not duplicates
                    and is_triggerable(
                        {"severity": hit["severity"], "stance": hit["direction"], "affected_symbols": [sym]},
                        {sym.lower()},
                        cfg.event.min_severity,
                    )
                )
                receipt = _queue_gold_reference_hit(ms, sym, hit, authorized=allowed, now=now)
                if receipt:
                    queued.append(receipt["notification_id"])
    if user_lines.coverage:
        coverage["user_alert_lines"] = {
            "status": "observed"
            if all(v["status"] == "observed" for v in user_lines.coverage.values())
            else "coverage_unknown",
            "assets": user_lines.coverage,
        }
    if not dry_run:
        ms.state_set("price_sentinel_coverage", {"at": now.isoformat(), "assets": coverage})
    limited = any(
        v["status"] != "observed"
        or v.get("daily", {}).get("status") == "failed"
        or v.get("futures_fx_reference", {}).get("status") == "failed"
        or v.get("intraday", {}).get("status") == "failed"
        or v.get("return_reference") in {"approved_history_unavailable", "insufficient_history"}
        for v in coverage.values()
    )
    return {
        "status": "coverage_limited" if limited else "ok",
        "checked": len(symbols),
        "detected": len(detected),
        "alerted": len(accepted),
        "accepted_by_channel": len(accepted),
        "notifications_queued": len(set(queued)),
        "symbols": list(dict.fromkeys(accepted)),
        "detected_symbols": list(dict.fromkeys(detected)),
        "price_alerts": user_lines,
        "coverage": coverage,
        "dry_run": dry_run,
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(run())
