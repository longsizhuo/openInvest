"""每标的报警线求值的 IO 壳（C8）：拉价 + 今日涨跌 → calc.price_alerts.evaluate。

jobs/price_sentinel（判触发）和 services/skill_views（status 显示距离）共用，保证两处
价格口径一致：持仓走 utils.quotes.get_quote（黄金积存金按克价，同 status），
只跟踪未持仓的标的走行情源原价。纯规则求值在 calc/price_alerts.py。
"""
from __future__ import annotations

from datetime import timedelta, timezone
from decimal import Decimal
import logging
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple

from openinvest.calc.price_alerts import evaluate

log = logging.getLogger(__name__)

_DAY_RULES = ("day_drop_pct", "day_rise_pct")
_COST_RULE = "drawdown_from_cost_pct"


def fetch_quote(symbol: str, holding: Optional[Dict[str, Any]] = None):
    """最新报价（QuoteSnapshot | None）。持仓行与 status 同口径（克价黄金按 gold_cny_per_gram）；
    没有持仓行的跟踪标的用裸 symbol 走 direct。"""
    from openinvest.services.skill_views import _is_gold_gram
    from openinvest.utils.quotes import get_quote

    h = holding or {"symbol": symbol}
    return get_quote({**h, "proxy_kind": "gold_cny_per_gram"} if holding and _is_gold_gram(h) else h)


def _bank_user_alert_quote(store, symbol, alerts, now):
    """Use one approved bank posting, and the approved previous session for day rules."""
    from openinvest.services.review_plans import load_approved_native_bank_quote
    from openinvest.utils.market_observation import utc_time
    from openinvest.utils.quotes import QuoteSnapshot

    raw = load_approved_native_bank_quote(store, symbol, now=now)
    stamp = utc_time(raw["observed_at"])
    session = stamp.astimezone(timezone(timedelta(hours=8))).date()
    midpoint = float((Decimal(str(raw["bid"])) + Decimal(str(raw["ask"]))) / 2)
    extra = {"day_change_source_qualified": False}
    tape_id = None
    if any(alerts.get(rule) is not None for rule in _DAY_RULES):
        from openinvest.core.runner.loaders import load_committee_history

        tape = load_committee_history(symbol, "5d", store, fetch=None, as_of=now, include_live_quote=False)
        if not tape.empty:
            prior = tape[tape.index.date < session]
            if not prior.empty:
                extra = {"day_change_pct": (midpoint / float(prior["Close"].iloc[-1]) - 1) * 100,
                         "day_change_source_qualified": True}
                tape_id = tape.attrs["native_bank_tape_id"]
    source = {"symbol": symbol, "provider_symbol": symbol, "currency": "CNY", "quote_fresh": True,
              "quote_asof": raw["observed_at"], "received_at": raw["received_at"]}
    quote = QuoteSnapshot(symbol=symbol, price=midpoint, currency="CNY", unit="g", extra=extra,
                          last_updated=session.isoformat(), price_basis="native_bank_bid_ask_midpoint",
                          observed_at=raw["observed_at"], is_reference=False, source_observation=source)
    return quote, raw, tape_id


def evaluate_bank_alerts(store, alerts, holding, *, cost_qualification=None, ledger_domain=None, now=None):
    """Return bank alert results and their public input posting, separate from portfolio marks."""
    from openinvest.calc.position_scenarios import canonical_unit
    from openinvest.services.ledger_evidence import valuation_unit_mapping
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL
    from openinvest.utils.market_observation import observation_now

    from openinvest.services.review_plans import NativeBankQuoteUnavailable

    symbol = _BANK_GOLD_SYMBOL
    try:
        quote, raw, tape_id = _bank_user_alert_quote(store, symbol, alerts, now or observation_now())
    except (FileNotFoundError, NativeBankQuoteUnavailable):
        results = evaluate_symbol(symbol, alerts, holding, price=None, extra={"day_change_source_qualified": False})
        return None, None, None, results

    price_rules = {key: value for key, value in alerts.items() if key != _COST_RULE}
    results = evaluate_symbol(symbol, price_rules, holding, price=quote.price,
                              extra=quote.extra, last_updated=quote.last_updated)
    if alerts.get(_COST_RULE) is not None:
        native_cost = (holding and ledger_domain in ("client_reported", "broker_live")
                       and str(holding.get("symbol") or "").upper() == symbol
                       and canonical_unit(holding.get("unit_label")) == "g"
                       and valuation_unit_mapping(holding)[0])
        results += evaluate_symbol(symbol, {_COST_RULE: alerts[_COST_RULE]}, holding, price=raw["bid"],
                                   cost_qualification=cost_qualification if native_cost else None,
                                   native_quote_qualified=True, quote_currency=quote.currency)
    return quote, raw, tape_id, results


def _day_change(
    symbol: str, holding: Optional[Dict[str, Any]], extra: Mapping[str, Any], last_updated: Optional[str],
) -> Tuple[Optional[float], Optional[str]]:
    """(最新日线涨跌 %（最新价 vs 前收）, 这根日线的日期 YYYY-MM-DD)。direct 行情自带
    extra.day_change_pct + last_updated；黄金克价等没有的，取行情代理（yfinance_proxy 或 symbol）最近两根日线
    （美元口径，日内汇率变动忽略）。拉不到 → (None, None)。
    日期是休市日去重的依据：休市时这根线停在上一交易日，不是「今日」。"""
    if (extra or {}).get('day_change_source_qualified') is False:
        return None, None
    v = (extra or {}).get("day_change_pct")
    if v is not None and last_updated:
        return float(v), str(last_updated)[:10]
    try:
        from openinvest.utils.exchange_fee import get_history_data

        frame = get_history_data(str((holding or {}).get("yfinance_proxy") or symbol), "5d")
        from openinvest.utils.market_observation import frame_observation
        if frame_observation(frame).get('history_basis_qualified') is False:
            return None, None
        closes = frame["Close"].dropna()
        if len(closes) < 2 or not closes.iloc[-2]:
            return None, None
        pct = (float(closes.iloc[-1]) / float(closes.iloc[-2]) - 1.0) * 100.0
        return (pct, closes.index[-1].strftime("%Y-%m-%d")) if math.isfinite(pct) else (None, None)
    except Exception as e:  # noqa: BLE001  行情代理挂了只让日涨跌规则"无法判定"，不拖垮其它规则
        log.warning("[%s] 今日涨跌拉取失败: %s", symbol, e)
        return None, None


def evaluate_symbol(
    symbol: str,
    alerts: Mapping[str, Any],
    holding: Optional[Dict[str, Any]],
    *,
    price: Optional[float],
    extra: Optional[Mapping[str, Any]] = None,
    last_updated: Optional[str] = None,
    cost_qualification: Optional[Mapping[str, Any]] = None,
    native_quote_qualified: bool = False,
    quote_currency: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """某标的的全部已设规则求值（calc.price_alerts.evaluate 的结果）。

    price / extra / last_updated 由调用方给（哨兵刚拉的 quote；status 已拉过的持仓价），本函数只在设了
    日涨跌规则且 quote 没带时才补拉日涨跌。drawdown_from_cost 只对有成本的在持仓位判（追踪仓 / 零仓位无成本 → 无法判定）。
    """
    avg_cost = None
    # The quote adapter attests the native scale from provider metadata. Do not
    # apply a second exchange-suffix guess that rejects verified listings.
    native_currency = quote_currency if native_quote_qualified else None
    grade = cost_qualification or {}
    cost_ok = (holding and not holding.get('is_tracking_only') and native_quote_qualified
        and grade.get('cost_basis') in {'client_recorded','client_observed_balance'}
        and grade.get('current_quantity') in {'client_recorded','client_observed_balance'}
        and (grade.get('valuation_unit_mapping') or {}).get('qualified') is True
        and native_currency is not None and str(holding.get('cost_currency') or '') == native_currency
        and quote_currency == native_currency)
    if cost_ok:
        try:
            value, units = holding.get('avg_cost'), holding.get('units')
            if not isinstance(value,bool) and not isinstance(units,bool):
                value, units = float(value), float(units)
                if math.isfinite(value) and value>0 and math.isfinite(units) and units>0:avg_cost=value
        except (TypeError,ValueError):pass
    day, bar = _day_change(symbol, holding, extra or {}, last_updated) if any(
        alerts.get(r) is not None for r in _DAY_RULES) else (None, None)
    results=evaluate(alerts, price=price, avg_cost=avg_cost, day_change_pct=day, day_bar=bar)
    for result in results:
        if result['rule']=='drawdown_from_cost_pct' and avg_cost is None:
            result['qualification']='native_cost_quantity_or_quote_unverified'
            result['text']+='；成本/数量/报价币种单位未核对'
    return results
