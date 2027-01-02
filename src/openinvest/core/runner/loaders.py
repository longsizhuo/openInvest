"""loaders — sentiment / valuation / insights / 默认组合摘要 loader（从 committee_runner.py 拆分，逻辑不变）。"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, Optional

from openinvest.calc.intel_radar import (
    VALID_INTEL_MODES,
    VALID_ROLES,
    filter_for_role,
    format_role_intel_brief,
)
from openinvest.core.config import load_config
from openinvest.core.evidence_eligibility import EvidenceIntegrityError
from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL
from openinvest.utils.advisory import require_research_account
from openinvest.utils.exchange_fee import get_history_data

log = logging.getLogger(__name__)


def load_committee_history(symbol, period, store, *, fetch, as_of=None, include_live_quote=True):
    """Load market inputs shared by the Direct and Coordinator paths.

    The local native bank tape is an input from an independently approved
    collector. Its registry approval covers the entire JSON object and can be
    withdrawn. No fetching or credential handling is performed in this lane.
    """
    if symbol.upper() != _BANK_GOLD_SYMBOL:
        return fetch(symbol, period)

    import json
    from datetime import date, timedelta, timezone
    from decimal import Decimal
    import pandas as pd

    from openinvest.calc.bank_entry_evidence import (
        _decimal, format_bank_entry_evidence, format_current_bank_entry_evidence,
        historical_bank_entry_evidence,
    )
    from openinvest.calc.timeframe_analysis import display_market_price
    from openinvest.core.evidence_eligibility import Eligibility, EvidenceIntegrityError, EvidenceUnavailable, digest
    from openinvest.services.native_bank_calendar import (
        NATIVE_BANK_TAPE_MAX_AGE, bank_posting_schedule_brief,
    )
    from openinvest.utils.market_observation import native_bank_posting_deadline, observation_now, utc_time

    bank_zone = timezone(timedelta(hours=8))
    cutoff = utc_time(as_of if as_of is not None else observation_now())
    tape_path = store.data_root / "integrity" / "native-bank-tape.json"
    try:
        try:
            tape_bytes = tape_path.read_bytes()
        except FileNotFoundError as exc:
            raise EvidenceUnavailable("native bank tape not published") from exc
        payload = json.loads(tape_bytes)
        if not isinstance(payload, dict):
            raise EvidenceIntegrityError("invalid native bank tape manifest")
        expected = {
            "contract": "openinvest.native_bank_tape.v1", "symbol": _BANK_GOLD_SYMBOL,
            "source_id": _BANK_GOLD_SOURCE, "currency": "CNY", "unit": "g",
            "origin": "live", "series": "completed_after_hours",
        }
        if not cutoff or any(payload[k] != value for k, value in expected.items()):
            raise EvidenceUnavailable("native bank tape identity or analysis time unavailable")
        valid_until = utc_time(payload["valid_until"]) if isinstance(payload["valid_until"], str) else None
        if valid_until is None:
            raise EvidenceIntegrityError("invalid native bank tape expiry")
        if cutoff >= valid_until:
            raise EvidenceUnavailable("native bank tape validity has expired")
        quotes = payload["quotes"]
        if not isinstance(quotes, list):
            raise EvidenceIntegrityError("invalid native bank tape quote list")
        if not quotes:
            raise EvidenceUnavailable("native bank tape has no quotes")
        tape_id = "native_bank_tape:" + digest(payload)
        if not Eligibility(store.data_root).allows(tape_id, payload, "advice"):
            raise EvidenceUnavailable("native bank tape has no current approval")
        cutoff_day = cutoff.astimezone(bank_zone).date().isoformat()
        rows = []
        for quote in quotes:
            observed, received = (
                utc_time(quote[key]) if isinstance(quote[key], str) else None
                for key in ("observed_at", "received_at")
            )
            if not observed or not received or not observed <= received <= cutoff:
                raise EvidenceUnavailable("native bank quote was not available at analysis time")
            session = observed.astimezone(bank_zone).date().isoformat()
            if rows and session <= rows[-1]["date"]:
                raise EvidenceUnavailable("native bank tape sessions are not strictly increasing")
            bid, ask = quote["bid"], quote["ask"]
            try:
                ordered = 0 < _decimal(bid) <= _decimal(ask)
            except ValueError as exc:
                raise EvidenceUnavailable("native bank tape has invalid source prices") from exc
            if not ordered:
                raise EvidenceUnavailable("native bank tape has crossed or invalid prices")
            rows.append({"date": session, "bid": bid, "ask": ask,
                         "observed_at": observed.isoformat(), "received_at": received.isoformat()})
        evidence_limit = observed + NATIVE_BANK_TAPE_MAX_AGE
        holiday_candidate_id = None
        if "holiday_bridge" in payload:
            from openinvest.services.native_bank_tape import verified_holiday_bridge

            holiday_candidate_id = verified_holiday_bridge(store, payload, cutoff)
            if holiday_candidate_id is None:
                raise EvidenceUnavailable("native bank tape holiday coverage is unverified")
            evidence_limit = valid_until
        if not received < valid_until <= evidence_limit:
            raise EvidenceUnavailable("native bank tape validity is inconsistent with the final observation")
        latest_observed = observed
        today = rows[-1] if rows[-1]["date"] == cutoff_day else None
        close_proof = None
        if today:
            from openinvest.services.native_bank_tape import verified_same_day_close

            close_proof = verified_same_day_close(store, payload, cutoff)
            if not close_proof:
                rows.pop()  # Keep the earlier prefix for legacy or unproved same-day rows.
        if not rows:
            raise EvidenceUnavailable("native bank tape has no earlier completed sessions")
        missing_session = payload.get("first_missing_prior_session")
        if missing_session is not None and date.fromisoformat(missing_session) >= date.fromisoformat(rows[0]["date"]):
            raise EvidenceUnavailable("native bank missing-session boundary overlaps admitted history")
        observed = utc_time(rows[-1]["observed_at"])
        received = utc_time(rows[-1]["received_at"])
        if cutoff >= (evidence_limit if observed == latest_observed else observed + NATIVE_BANK_TAPE_MAX_AGE):
            raise EvidenceUnavailable("earlier completed bank session is too old")
        entry = historical_bank_entry_evidence(rows, as_of=cutoff, verified_close_received_at=received if close_proof else None)
        closes = [float((Decimal(str(row["bid"])) + Decimal(str(row["ask"]))) / 2) for row in rows]
        if not all(math.isfinite(close) and close > 0 for close in closes):
            raise EvidenceUnavailable("native bank midpoint cannot be represented")
        # The dated midpoint is a market reference, never a wallet valuation or fill.
        price, latest_session = closes[-1], rows[-1]["date"]
        frame = pd.DataFrame({"Close": closes}, index=pd.to_datetime([row["date"] for row in rows]))
        observation = {
            "symbol": _BANK_GOLD_SYMBOL, "provider": _BANK_GOLD_SOURCE, "fetch_status": "ok",
            "price_basis": "native_bank_bid_ask_midpoint", "received_at": received.isoformat(),
            "bar_asof": observed.isoformat(), "session_date": latest_session,
            "market_state": "closed", "freshness": "completed_session_reference",
            "quote_fresh": False, "history_basis_qualified": True,
            "history_basis": "approved_native_bank_bid_ask_midpoint",
        }
        if missing_session is not None:
            observation["first_missing_prior_session"] = missing_session
        reference = {
            "product": _BANK_GOLD_SYMBOL, "available_at": received.isoformat(),
            "price": price, "display_price_literal": display_market_price(price),
            "currency": "CNY", "unit": "g", "asof": observed.isoformat(), "status": "qualified",
            "source_ref": "market_reference:" + digest({"tape": tape_id, "observation": observation}),
            "scope": "market_snapshot_not_position_quote", "price_basis": observation["price_basis"],
            "market_state": "closed", "freshness": "completed_session_reference", "is_fresh": False,
        }
        if close_proof:
            reference["native_bank_close_proof"] = close_proof
        frame.attrs.update(
            source_observation=observation, native_bank_market_reference=reference,
            native_bank_tape_id=tape_id, native_bank_tape_valid_until=valid_until.isoformat(),
            native_bank_completed_quotes=rows,
        )
        if holiday_candidate_id is not None:
            frame.attrs["native_bank_holiday_candidate_id"] = holiday_candidate_id
        posting = ""
        if include_live_quote:
            from openinvest.services.review_plans import NativeBankQuoteUnavailable, load_approved_native_bank_quote
            try:
                quote = load_approved_native_bank_quote(store, symbol, now=cutoff)
            except (FileNotFoundError, NativeBankQuoteUnavailable):
                quote = None
            quote_at = utc_time(quote["observed_at"]) if quote else None
            same_posting = bool(today and quote_at == latest_observed
                                and _decimal(quote["bid"]) == _decimal(today["bid"])
                                and _decimal(quote["ask"]) == _decimal(today["ask"]))
            if quote_at and (quote_at > latest_observed or same_posting):
                frame.attrs["native_bank_quote"] = quote
                midpoint = float((Decimal(str(quote['bid'])) + Decimal(str(quote['ask']))) / 2)
                frame.attrs['native_bank_market_reference'] = {
                    **reference, 'price': midpoint, 'display_price_literal': display_market_price(midpoint),
                    'asof': quote['observed_at'], 'available_at': quote['received_at'],
                    'source_ref': 'market_reference:' + digest(quote),
                    'market_state': 'unknown', 'freshness': 'observed_quote', 'is_fresh': True,
                }
                quote_day = quote_at.astimezone(bank_zone).date().isoformat()
                earlier_postings = [row for row in rows if row['date'] < quote_day]
                from openinvest.services.native_bank_capture import load_published_bank_prefix

                intraday = load_published_bank_prefix(store, quote, as_of=cutoff)
                if intraday:
                    frame.attrs["native_bank_intraday_quotes"] = intraday
                posting = (
                    format_current_bank_entry_evidence(
                        quote, prior_completed=earlier_postings, intraday_postings=intraday,
                        as_of=cutoff, valid_until=native_bank_posting_deadline(quote_at),
                    ) + "\n\n"
                    "Completed sessions below describe earlier conditions. The current posting is separate from daily indicators.\n"
                )
        if include_live_quote and today and not posting and not close_proof:
            posting = "No independently approved current bank posting is available. "
        coverage_note = (f"The official bank session {missing_session} lacks paired closing evidence. "
                         "Historical comparisons use only the verified consecutive segment after that session.\n"
                         if missing_session is not None else "")
        frame.attrs["native_bank_entry_brief"] = (
            posting + f"Most recent completed bank session used for historical comparison: {latest_session} (Taipei). "
            "Chart inputs are observed midpoints.\n" + coverage_note + format_bank_entry_evidence(
                entry, alongside_current="native_bank_quote" in frame.attrs)
        )
        if include_live_quote:
            frame.attrs["native_bank_schedule_brief"] = bank_posting_schedule_brief(cutoff)
        return frame
    except EvidenceUnavailable as exc:
        log.info("native_bank_tape_unavailable", extra={"symbol": symbol, "reason": str(exc)})
        frame = pd.DataFrame()
        frame.attrs["native_bank_tape_unavailable"] = True
        frame.attrs["native_bank_tape_reason"] = str(exc)
        return frame


def add_bank_entry_brief(market, frame):
    attrs = getattr(frame, "attrs", {})
    parts = (market, attrs.get("native_bank_entry_brief"), attrs.get("native_bank_schedule_brief"))
    return "\n\n".join(part for part in parts if part)


def add_gold_reference_history(market, symbol, frame, store, *, fetch):
    """Give confirmed CNY/g holders same-period market returns for both legs."""
    if symbol != "GC=F":
        return market
    from openinvest.services.gold_reference_returns import FX, completed_return_brief, reference_holding
    from openinvest.utils.market_observation import observation_now

    if reference_holding(store) is None:
        return market
    try:
        fx = fetch(FX, "1mo")
        brief = completed_return_brief(frame, fx, observation_now())
    except (AttributeError, IndexError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as exc:
        log.debug("CNY/g market history unavailable: %s", type(exc).__name__)
        brief = ""
    return market + "\n\n" + (brief or "Completed GC=F × USD/CNY reference returns (CNY/g): unknown.")


def add_jd_gold_market_quote(market, target, position, store):
    """Supplement an explicitly selected holding with public channel evidence."""
    from openinvest.services.jd_gold_quote import PRODUCT, capture_jd_gold_quote, jd_gold_quote_brief

    if target.get("symbol") != "GC=F" or target.get("gold_review_product") != PRODUCT:
        return market, None
    quantity = (position or {}).get("quantity") or {}
    value = quantity.get("value")
    if ((position or {}).get("symbol") != "GC=F" or quantity.get("status") != "qualified"
            or quantity.get("unit") != "g" or type(value) not in (int, float)
            or not math.isfinite(value) or value <= 0):
        return market, None
    from openinvest.services.gold_reference_returns import reference_holding

    if reference_holding(store) is None:
        return market, None
    observation = capture_jd_gold_quote()
    return market + "\n\n" + jd_gold_quote_brief(observation), observation


def load_named_gold_close(target, position):
    """Fetch only for an explicitly configured CNY/gram holding with bound quantity."""
    from openinvest.services.gold_named_review import capture_named_gold_close, is_named_gold_contract

    contract = target.get("gold_review_contract")
    quantity = (position or {}).get("quantity") or {}
    if (target.get("symbol") != "GC=F" or not is_named_gold_contract(contract)
            or (position or {}).get("symbol") != "GC=F" or quantity.get("status") != "qualified"
            or quantity.get("unit") != "g" or not quantity.get("source_ref")
            or type(quantity.get("value")) not in (int, float)
            or not math.isfinite(quantity["value"]) or quantity["value"] <= 0):
        return None
    # The position loader only qualifies GC=F grams for the CNY metal-proxy
    # valuation mapping. A vendor lookup cannot supply this account fact.
    return capture_named_gold_close(contract)


def add_named_gold_close(market, observation):
    if observation is None:
        return market
    from openinvest.services.gold_named_review import named_gold_close_brief
    return market + "\n\n" + named_gold_close_brief(observation)


def add_bank_plan_trigger_evidence(market, plan_brief):
    """Put the approved trigger's public sides in the citeable market input."""
    for observation in getattr(plan_brief, 'bank_triggers', ()):
        quote = observation['quote']
        market += (
            f"\n\nBANK POSTING AT PREVIOUS PLAN TRIGGER (plan {observation['plan_id']}, "
            f"observed {quote['observed_at']}). "
            f"Bank bid {quote['bid']:.5f} CNY/g, bank ask {quote['ask']:.5f} CNY/g. "
            "Use this dated posting to explain the earlier trigger. Recheck both sides for an entry or exit now."
        )
    return market


def add_private_bank_cost_review(summary, requests):
    """Explain the bound review to the decision roles without putting account evidence in market citations."""
    if not any(request.get("bank_cost_review") is True for request in requests):
        return summary
    return (
        "=== PRIVATE BANK ENTRY COST REVIEW ===\n"
        "An approved posting from the held bank product prompted a review because its customer buy price was below "
        "the qualified book cost before fees. Use the current typed position and posting facts to compare "
        "a small addition, continued holding, and risk reduction. A lower posted price alone does not establish "
        "a lower all-in cost, favorable returns, an execution amount, or authority to trade.\n\n"
        + summary
    )



def add_news_reaction(market, symbol, frame, event_brief, research, as_of):
    """Bind a source release to the last two adjacent completed trading-day closes."""
    from datetime import datetime, time, timedelta
    import json
    from zoneinfo import ZoneInfo
    from openinvest.calc.news_reaction import compare_news_reaction
    from openinvest.services.symbol_map import news_symbols_for
    from openinvest.utils.exchange_fee import macro_daily_source
    from openinvest.utils.market_observation import utc_time

    reports = getattr(event_brief, "release_reports", ())
    sentiments = getattr(event_brief, "finbert_reports", ())
    if (not reports and not sentiments) or len(frame) < 2:
        return market, None
    qualified = macro_daily_source(frame, symbol, max_age=4, now=as_of)
    if not qualified:
        return market, None
    source, close, _ = qualified
    if (source.get("latest_bar_completed") is not True or source.get("history_basis_qualified") is not True
            or not source.get("currency")):
        return market, None
    zone = ZoneInfo(source["exchange_timezone"])
    previous_bar = frame.index[-2]
    previous_day = (previous_bar.tz_convert(zone) if previous_bar.tzinfo else previous_bar).date()
    previous = float(frame["Close"].iloc[-2])
    closed = utc_time(source["completion_ends"][source["session_date"]])
    pair = {previous_day.isoformat(): previous, source["session_date"]: close}
    if (source.get("daily_close_pair") != pair or previous_day.isoformat() not in source["completed_session_dates"]
            or not 0 < (closed.astimezone(zone).date() - previous_day).days <= 4):
        return market, None
    prior_end = utc_time(source["completion_ends"].get(previous_day.isoformat()))
    # An already started successor can certify a prior close without publishing
    # its exact time. In that case only next-day releases can bracket the pair.
    previous_by = prior_end or datetime.combine(previous_day + timedelta(days=1), time.min, tzinfo=zone)
    bar = {"previous_session": previous_day.isoformat(), "previous_close": previous,
           "previous_close_by": previous_by.isoformat(), "session": source["session_date"],
           "closed_at": closed.isoformat(), "close": close, "received_at": source["received_at"],
           "currency": source["currency"], "price_basis": source["price_basis"]}
    if sentiments:
        aliases = news_symbols_for(symbol)
        sentiments = [record for record in sentiments if aliases.intersection(record["affected_symbols"])]
    reaction = compare_news_reaction(symbol, reports, bar, research, as_of,
                                     sentiments=sentiments, closes=frame["Close"].iloc[-120:].to_numpy())
    if reaction is None:
        return market, None
    # Only the observed close pair belongs in the market citation catalog.
    return market + "\n" + json.dumps({"completed_close_pair": bar, "return_fraction": reaction["price_reaction"]["return_fraction"]},
                                       ensure_ascii=False, sort_keys=True, allow_nan=False), reaction


def load_committee_research(bundle_ref, *, as_of=None, event_as_of=None):
    """Resolve the whole public bundle once, against the local decision clock."""
    require_research_account(bundle_ref)
    if bundle_ref is None:
        return None
    from openinvest.core.decision_evidence import utc_now
    from openinvest.core.memory_store import MemoryStore
    from openinvest.services.research_bundle import resolve_research_view

    now = utc_now()
    cutoff = as_of or event_as_of or now
    if cutoff.utcoffset() is None or (event_as_of is not None and event_as_of.utcoffset() is None):
        raise ValueError("committee research requires a timezone-aware cutoff")
    if cutoff > now or (event_as_of is not None and cutoff > event_as_of):
        raise ValueError("research cutoff is later than the committee analysis")
    return resolve_research_view(bundle_ref, cutoff, "advice", root=MemoryStore().data_root)


def load_position_facts(symbol, pm, ledger_evidence, frame, current_price, *, advisory=False):
    """Use already loaded account/market inputs; never fetch or parse prose."""
    from openinvest.services.position_facts import build_position_facts
    from openinvest.core.decision_evidence import utc_now
    from openinvest.utils.base_currency import base_currency
    from openinvest.utils.portfolio_summary import source_status_readable
    if advisory:
        return build_position_facts(symbol, frame=frame, current_price=current_price,
                                    cash_currency=base_currency(), analysis_as_of=utc_now())
    readable = source_status_readable(ledger_evidence or {})
    ledger_stamp = pm.portfolio.get('updated') if readable else None
    user_stamp = pm.user.get('updated')
    return build_position_facts(symbol, holding=pm.holdings.find(symbol) if readable else None,
        ledger_evidence=ledger_evidence, frame=frame, current_price=current_price,
        cash=pm.cash if readable else None, cash_currency=base_currency(), user_constraints=pm.user,
        ledger_visible_at=str(ledger_stamp) if ledger_stamp else None,
        user_visible_at=str(user_stamp) if user_stamp else None, analysis_as_of=utc_now())

def load_market_reference(symbol, frame, current_price):
    """Use the supplied market frame only; never inspect a position or fetch."""
    from openinvest.services.position_facts import build_market_reference
    attributes = getattr(frame, "attrs", {})
    reference = attributes.get("native_bank_market_reference")
    if (symbol.upper() == _BANK_GOLD_SYMBOL and attributes.get("native_bank_tape_id")
            and reference is not None
            and (reference["price"] == current_price or attributes.get('native_bank_quote'))):
        return reference
    return build_market_reference(symbol, frame=frame, current_price=current_price)

def load_prior_insights(asset: Dict[str, Any], pm: Optional[PortfolioManager] = None) -> str:
    """读 memory/insights/*.md → Dreaming 长期行为模式

    历史漂移背景（2026-05-16）: 这段代码原本在 jobs/daily_report.py:_gather_relevant_insights
    和 scripts/skill.py:_gather_relevant_insights 各有一份完全相同的副本，且
    run_committee_for_symbol（service layer）从来没调，导致 Web/GUI 路径的 LLM
    永远看不到 Dreaming long-term insights。统一提到这里作为 shared loader 后，
    三路径自动同步。

    Args:
        asset: strategy.target_assets 单项（dict 含 symbol/display_name 等）
        pm: PortfolioManager 实例（不传则现 new 一个，复用 store.root 路径）

    Returns:
        所有匹配 insights 拼接的 markdown，空字符串表示无相关。
    """
    try:
        if pm is None:
            pm = PortfolioManager()
        store = pm.store
        insights_dir = store.root / "insights"
        if not insights_dir.exists():
            return ""
        # 用与 Dreaming 写文件时同一个 _slugify（. / - / = 都转 _），否则 510300.SS
        # 这类带点/横杠的 symbol 永远匹配不上自己的 insight 文件（旧写法只 replace("=")
        # → "510300.ss" 找不到 "510300_ss_*.md"，带后缀的持仓静默拿不到长期洞察，CR 命中）。
        from openinvest.jobs.dreaming_calc import _slugify
        sym = _slugify(asset.get("symbol", ""))
        matches = []
        for f in sorted(insights_dir.glob("*.md")):
            if sym and sym in f.stem.lower():
                doc = store.read(f"insights/{f.stem}")
                if doc is not None:
                    matches.append(f"## {f.stem}\n{doc.body[:600]}")
        return "\n\n".join(matches)
    except Exception as e:  # noqa: BLE001
        log.warning(f"load_prior_insights graceful 退化 '': {type(e).__name__}: {e}")
        return ""


def load_sentiment_brief(event_brief: str = "") -> str:
    """市场情绪表盘 shared loader（确定性：VIX 分位保底 + CNN 锦上添花）。

    市场级跨资产共享 loader：session 跑一次（VIX/CNN 是市场级、跨资产相同），
    结果注入每个 run_committee(..., sentiment_brief=...)。

    任何失败 graceful 退化空字符串，不阻断 committee。CNN 不可达时 VIX 分位照常输出
    （绝不单点故障，见 utils/sentiment.py 设计红线）。
    """
    try:
        from openinvest.utils.sentiment import build_sentiment_brief
        return build_sentiment_brief(event_brief)
    except Exception as e:  # noqa: BLE001
        log.warning(f"load_sentiment_brief graceful 退化 '': {type(e).__name__}: {e}")
        return ""


def append_event_stance_line(
    sentiment_brief: str, event_brief: str, symbol: str, *, tracks: Optional[Any] = None,
) -> str:
    """per-asset 净情绪行：从该资产视角过滤 event_brief（头行 [syms] 含本 symbol）附到
    sentiment_brief 末尾，返回新串（市场级共享 brief 不被改）。

    Direct（run_committee_for_symbol）与 Coordinator（prepare_committee_brief）共用。
    仅基座非空才附加（守"VIX 拿不到整块降级"红线）；无命中 / 失败 → 原样返回。
    tracks = strategy 资产的可选 `tracks` 字段（issue #26 用户声明追踪的指数）。
    """
    try:
        if (getattr(event_brief,"source_quality",{}) or {}).get("current_unqualified_events"):
            return sentiment_brief+"\nEVENT_STANCE: unknown (source acquisition verification incomplete; not a neutral or zero-news signal)" if sentiment_brief else sentiment_brief
        from openinvest.utils.sentiment import event_stance_line_for_symbol
        line = event_stance_line_for_symbol(event_brief, symbol, tracks=tracks)
    except Exception as e:  # noqa: BLE001  聚合行失败不阻断委员会
        log.warning(f"per-asset EVENT_STANCE 行构建失败 graceful 跳过: {e}")
        return sentiment_brief
    return sentiment_brief + "\n" + line if (line and sentiment_brief) else sentiment_brief


def load_valuation_brief(
    symbol: str, price_quantile_2y: Optional[float] = None,
) -> str:
    """估值 shared loader（确定性：trailing PE + 价格分位，仅权益类，per-asset）。

    黄金/商品类返回 ""（它们的"基本面"=货币因素走 Macro）。任何失败 graceful 退化 ""。
    A 股 / 港股可追加个人版利润表或托管用户授权的 Equibles 摘要。
    两个数据源独立降级。
    """
    if symbol.upper() == _BANK_GOLD_SYMBOL:
        return ""
    try:
        from openinvest.utils.valuation import build_valuation_brief
        valuation = build_valuation_brief(symbol, price_quantile_2y)
    except Exception as e:  # noqa: BLE001
        log.warning("Valuation unavailable (%s)", type(e).__name__)
        valuation = ""
    try:
        from openinvest.utils.equibles import build_fundamentals_brief
        fundamentals = build_fundamentals_brief(symbol)
    except Exception as e:  # noqa: BLE001
        log.warning("Equibles unavailable (%s)", type(e).__name__)
        fundamentals = ""
    return "\n".join(p for p in (valuation, fundamentals) if p)


def _build_default_portfolio_summary(pm: PortfolioManager) -> str:
    """service layer 默认 portfolio_summary 拼装（含集中度 + 总资产 + 浮盈）

    2026-05-19 修复：Direct 路径（scripts/skill.py:cmd_run_committee）调
    run_committee_session 时**没传** portfolio_summary_override，service layer
    之前自拼的简化版只 4 行，缺总资产 / 缺所有持仓 / 缺集中度数字。Risk Officer
    自己算集中度连续 6 天错（真实 33.4% → 算成 81.6%），推荐错误"减仓"。

    现在默认行为：
    1. 遍历 pm.holdings 一次性拉所有实仓 current_prices（5d yfinance close）。
       N 个资产 = N 次 get_history_data，多数用户 ≤5 个 holding，总耗时 < 5s。
    2. 用 utils.fx.total_portfolio_value_cny 多币种折算总资产。
    3. 调 utils.portfolio_summary.portfolio_summary_text 拼完整版（与 cron 路径
       daily_report.py 用同一个 helper）。

    cron 路径仍走 portfolio_summary_override（daily_report.py 自己拼的版本
    包含 data_warnings 陈旧告警，service layer 拿不到那些）。

    Args:
        pm: PortfolioManager 实例

    Returns:
        portfolio_summary 完整文本（含集中度数字）。任何子步骤失败都 graceful
        退化到旧版精简版，不阻断 committee 主流程。
    """
    try:
        from openinvest.utils.exchange_fee import get_history_data
        from openinvest.utils.fx import total_portfolio_value_cny, unvalued
        from openinvest.utils.portfolio_summary import portfolio_summary_text
        from openinvest.utils.quotes import get_quote, is_eastmoney_fund

        # 一次性拉所有实仓 current_prices。
        # 黄金 GC=F 必须走 get_gold_snapshot 反推 spot_cny_per_gram（与持仓的
        # unit=克、cost_currency=CNY 同口径）；直接用 get_history_data("GC=F")
        # 返回的是 USD/oz，会让市值算错百倍。其他 yfinance symbol 走 5d close。
        current_prices: Dict[str, float] = {}
        gold_reference = None
        for h in pm.holdings:
            if h.get("is_tracking_only"):
                continue
            sym = str(h.get("symbol") or "")
            if not sym or sym.upper() == _BANK_GOLD_SYMBOL:
                continue
            units = float(h.get("units", 0) or 0)
            if units <= 0:
                continue
            try:
                if sym == "GC=F":
                    # 黄金：克价 in CNY（与持仓 cost_currency=CNY 同口径，
                    # 避免 USD/oz × FX 算错百倍）
                    from openinvest.utils.gold_price import get_gold_snapshot
                    snap = get_gold_snapshot(offset_pct=0.0)
                    if snap is not None:
                        current_prices[sym] = float(snap.spot_cny_per_gram)
                        gold_reference = snap
                elif is_eastmoney_fund(h):
                    # 场外基金 yfinance 没有：走 quote 层的东方财富净值，与 status 同口径
                    quote = get_quote(h)
                    if quote is not None:
                        current_prices[sym] = quote.price
                else:
                    df = get_history_data(sym, "5d")
                    if df is not None and not df.empty:
                        # 当日 close=NULL（yfinance 收盘前半成型 bar）会读成 NaN：
                        # NaN 不入 current_prices（belt-and-suspenders，下游 fx 已防）。
                        c = float(df["Close"].iloc[-1])
                        if math.isfinite(c):
                            current_prices[sym] = c
            except Exception as e:  # noqa: BLE001
                log.warning(
                    f"_build_default_portfolio_summary: {sym} 价拉取失败已跳过: "
                    f"{type(e).__name__}: {e}"
                )

        from openinvest.utils.base_currency import base_currency
        total, _status = total_portfolio_value_cny(pm, current_prices, base=base_currency())
        kwargs = {"gold_reference": gold_reference} if gold_reference is not None else {}
        return portfolio_summary_text(pm, total, current_prices, excluded=unvalued(_status), **kwargs)
    except Exception as e:  # noqa: BLE001
        # A failed summary cannot promote an unverified ledger balance to available funds.
        log.warning(
            f"_build_default_portfolio_summary 失败，退化到精简版: "
            f"{type(e).__name__}: {e}"
        )
        risk_level = str(pm.user.get("risk_tolerance") or "未提供")
        return (
            f"用户风险偏好: {risk_level}\n"
            "⚠️ portfolio_summary 完整版构建失败。现金、可用资金、总资产和集中度均待核。"
        )

def has_bound_event_signals(brief: Any) -> bool:
    """Return True when an EventBrief carries bound trigger versions or release reports."""
    return bool(brief) and bool(
        getattr(brief, "event_versions", None) or getattr(brief, "release_reports", None)
    )


def load_intel_bundle(
    symbol: str,
    *,
    mode: Optional[str] = None,
    as_of: Optional[Any] = None,
    backtest_cutoff: Optional[str] = None,
    pm: Optional[PortfolioManager] = None,
) -> Dict[str, Any]:
    """Load role-isolated KB Wiki + TrendRadar intel slices for committee ablation.

    ``ValueError`` (invalid mode/as_of) and ``EvidenceIntegrityError`` propagate;
    adapter IO/subprocess failures degrade gracefully to empty role slices.
    """
    cfg = load_config().intel
    effective_mode = str(mode if mode is not None else cfg.mode or "legacy").strip().lower()
    if effective_mode not in VALID_INTEL_MODES:
        raise ValueError(
            f"intel.mode must be one of {sorted(VALID_INTEL_MODES)}, got {effective_mode!r}"
        )

    empty_roles = {role: "" for role in sorted(VALID_ROLES)}
    if effective_mode in {"legacy", "none"}:
        return {
            "mode": effective_mode,
            "roles": empty_roles,
            "kb_doc_ids": [],
            "radar_topic_ids": [],
            "degraded": False,
            "error": None,
        }

    store = pm.store if pm is not None else MemoryStore()
    use_kb = effective_mode in {"kb_only", "kb_and_radar"}
    use_radar = effective_mode in {"radar_only", "kb_and_radar"}

    kb_docs: list[Dict[str, Any]] = []
    radar_topics: list[Dict[str, Any]] = []
    errors: list[str] = []

    if use_kb:
        try:
            from openinvest.services.kb_export import search_kb

            live_qmd = as_of is None and backtest_cutoff is None
            sym_docs = search_kb(
                symbol,
                symbols=(symbol,),
                as_of=as_of,
                backtest_cutoff=backtest_cutoff,
                top_k=cfg.kb_top_k,
                store=store,
                use_qmd=live_qmd,
            )
            global_docs = search_kb(
                "",
                symbols=(),
                as_of=as_of,
                backtest_cutoff=backtest_cutoff,
                top_k=max(cfg.kb_top_k * 2, 10),
                store=store,
                use_qmd=False,
            )
            by_id: Dict[str, Dict[str, Any]] = {}
            for d in [*sym_docs, *global_docs]:
                did = str(d.get("doc_id") or d.get("path") or "")
                prev = by_id.get(did)
                if prev is None or float(d.get("score") or 0.0) > float(prev.get("score") or 0.0):
                    by_id[did] = d
            kb_docs = sorted(
                by_id.values(),
                key=lambda item: (-float(item.get("score") or 0.0), str(item.get("path") or "")),
            )
        except (ValueError, EvidenceIntegrityError):
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("load_intel_bundle KB graceful fallback: %s: %s", type(exc).__name__, exc)
            errors.append(f"kb:{type(exc).__name__}")

    if use_radar:
        try:
            from openinvest.services.radar_adapter import build_radar_brief

            radar_res = build_radar_brief(
                symbols=[symbol],
                role=None,
                as_of=as_of,
                backtest_cutoff=backtest_cutoff,
                include_private_scoring=True,
                store=store,
            )
            radar_topics = list(radar_res.get("topics") or [])
        except (ValueError, EvidenceIntegrityError):
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("load_intel_bundle Radar graceful fallback: %s: %s", type(exc).__name__, exc)
            errors.append(f"radar:{type(exc).__name__}")

    roles: Dict[str, str] = {}
    used_kb_ids: list[str] = []
    used_radar_ids: list[str] = []
    seen_kb: set[str] = set()
    seen_radar: set[str] = set()

    for role in ("macro", "quant", "risk", "cio"):
        filtered = filter_for_role(
            role,
            kb_docs=kb_docs,
            radar_topics=radar_topics,
            target_symbol=symbol,
        )
        sliced = {
            "kb_docs": filtered["kb_docs"][: cfg.kb_top_k],
            "radar_topics": filtered["radar_topics"][: cfg.radar_top_k],
        }
        roles[role] = format_role_intel_brief(role, sliced)
        for d in sliced["kb_docs"]:
            did = str(d.get("doc_id") or d.get("path") or "")
            if did and did not in seen_kb:
                seen_kb.add(did)
                used_kb_ids.append(did)
        for t in sliced["radar_topics"]:
            tid = str(t.get("topic_id") or "")
            if tid and tid not in seen_radar:
                seen_radar.add(tid)
                used_radar_ids.append(tid)

    return {
        "mode": effective_mode,
        "roles": roles,
        "kb_doc_ids": used_kb_ids,
        "radar_topic_ids": used_radar_ids,
        "degraded": bool(errors),
        "error": "; ".join(errors) if errors else None,
    }


__all__ = [
    "has_bound_event_signals",
    "load_intel_bundle",
    "load_market_reference",
    "load_position_facts",
    "append_event_stance_line",
    "load_prior_insights",
    "load_sentiment_brief",
    "load_valuation_brief",
    "_build_default_portfolio_summary",
]
