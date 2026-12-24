"""Same-session CNY/g returns for the public futures/FX reference."""
from datetime import date, timedelta
import math
from zoneinfo import ZoneInfo

from openinvest.calc.gold import GOLD_OZ_PER_GRAM, format_paired_close_returns, paired_history_segments
from openinvest.calc.risk_observations import return_risk_observations
from openinvest.services.analysis_targets import qualified_holdings
from openinvest.utils.market_observation import DEFAULT_QUOTE_MAX_AGE, frame_observation, utc_time


GOLD, FX = "GC=F", "USDCNY=X"
KIND = "futures_fx_reference_return"
_LEG_CURRENCIES = {GOLD: "USD", FX: "CNY"}


def source_ids(witness):
    from openinvest.core.evidence_eligibility import digest

    return {"futures_fx_return_leg:" + digest({"leg": leg, "current": (witness.get("current_reference") or {}).get(
        "legs", {}).get(symbol)}) for symbol, leg in witness["legs"].items()}


def reference_holding(store, held=None):
    qualified = qualified_holdings(store) if held is None else held
    row, grade = qualified.get(GOLD, (None, {}))
    if (row and row.get("proxy_kind") == "gold_cny_per_gram" and row.get("cost_currency") == "CNY"
            and str(row.get("yfinance_proxy") or GOLD).upper() == GOLD
            and row.get("unit_label") in ("克", "g", "gram", "grams")
            and (grade.get("valuation_unit_mapping") or {}).get("qualified") is True):
        return row
    return None


def _source_ok(source, symbol, cutoff):
    acquired = utc_time(source.get("received_at"))
    return (source.get("contract") == "openinvest.market_observation.v1" and source.get("interval") == "1d"
            and source.get("provider") == "yfinance" and source.get("fetch_status") in ("ok", "cached")
            and source.get("symbol") == source.get("provider_symbol") == symbol
            and source.get("currency") == _LEG_CURRENCIES[symbol]
            and source.get("instrument_type") == ("FUTURE" if symbol == GOLD else "CURRENCY")
            and source.get("price_basis") == "adjusted_close" and source.get("history_basis_qualified") is True
            and acquired is not None and acquired <= cutoff)


def _daily_leg(frame, symbol, cutoff):
    if frame is None or frame.empty or "Close" not in frame:
        return None
    source = frame_observation(frame, now=cutoff)
    if (not _source_ok(source, symbol, cutoff) or str(frame.index[-1]) != source.get("bar_asof")
            or not frame.index.is_unique or not frame.index.is_monotonic_increasing):
        return None
    zone = ZoneInfo(source["exchange_timezone"])
    completed = set(source.get("completed_session_dates", ()))
    rows = []
    for index, close in frame["Close"].items():
        stamp = utc_time(index) if index.tzinfo is not None else index.replace(tzinfo=zone)
        label = stamp.astimezone(zone).date().isoformat()
        if label in completed and stamp <= utc_time(source["received_at"]):
            price = float(close)
            rows.append([label, price if math.isfinite(price) and price > 0 else None])
    return {"source": source, "rows": rows}


def _completed_pair(legs, now):
    ends = []
    date_label = legs[GOLD]["source"].get("session_date")
    for symbol, leg in legs.items():
        source = leg["source"]
        end = utc_time((source.get("completion_ends") or {}).get(date_label))
        if (date_label != source.get("session_date") or not leg["rows"] or leg["rows"][-1][0] != date_label
                or source.get("latest_bar_completed") is not True or source.get("daily_alert_eligible") is not True
                or source.get("latest_price_observed") is not True
                or end is None or end.astimezone(ZoneInfo(source["exchange_timezone"])).date().isoformat() != date_label
                or not end <= utc_time(source["received_at"]) <= now or now - end >= timedelta(days=1)):
            return None
        ends.append(end)
    return date_label, max(ends), min(ends) + timedelta(days=1)


def _live_pair(legs, reference, session_dates, now):
    from openinvest.utils.quotes import validate_gold_reference_plan_observation

    reference = validate_gold_reference_plan_observation(reference, now)
    if reference is None:
        return None
    current = {symbol: utc_time(leg["observed_at"]) for symbol, leg in reference["legs"].items()}
    oldest, newest = min(current.values()), max(current.values())
    if newest - oldest > timedelta(minutes=5):
        return None
    if not isinstance(session_dates, dict) or set(session_dates) != {GOLD, FX} or session_dates[GOLD] != session_dates[FX]:
        return None
    session = date.fromisoformat(session_dates[GOLD])
    for symbol, stamp in current.items():
        local = stamp.astimezone(ZoneInfo(legs[symbol]["source"]["exchange_timezone"])).date()
        if session != local and (symbol != GOLD or session != local + timedelta(days=1)):
            return None
    return session.isoformat(), newest, oldest + DEFAULT_QUOTE_MAX_AGE


def completed_return_brief(gold, fx, now):
    """Describe USD, FX and CNY/g changes on identical completed session dates."""
    legs = {}
    for symbol, frame in ((GOLD, gold), (FX, fx)):
        leg = _daily_leg(frame, symbol, now)
        if leg is None:
            return ""
        dates = [day for day, _ in leg["rows"]]
        if dates != sorted(set(dates)):
            return ""
        legs[symbol] = leg
    pair = _completed_pair(legs, now)
    if pair is None:
        return ""
    session = pair[0]
    gold_prices, fx_prices = (dict(legs[symbol]["rows"]) for symbol in (GOLD, FX))
    return format_paired_close_returns(gold_prices, fx_prices, session)


def evaluate(witness, at):
    """Rebuild the same paired history and observation on dispatch and recall."""
    try:
        now = utc_time(at)
        legs, reference = witness["legs"], witness.get("current_reference")
        thresholds = witness["thresholds"]
        if (now is None or set(legs) != {GOLD, FX}
                or set(thresholds) != {"tail_probability", "minimum_samples", "lookback"}):
            return None
        rows = {}
        for symbol, data in legs.items():
            source = data["source"]
            if not _source_ok(source, symbol, now):
                return None
            ordered = [label for label, _ in data["rows"]]
            completed = set(source.get("completed_session_dates", ()))
            if (ordered != sorted(set(ordered)) or not set(ordered) <= completed
                    or any(date.fromisoformat(day).isoformat() != day for day in ordered)):
                return None
            rows[symbol] = dict(data["rows"])
        timing = _live_pair(legs, reference, witness.get("live_session_dates"), now) if reference is not None else _completed_pair(legs, now)
        if timing is None:
            return None
        session, observed, expiry = timing
        earlier, prior = paired_history_segments(rows[GOLD], rows[FX], session)
        if reference is None:
            mark = rows[GOLD].get(session) * rows[FX].get(session) / GOLD_OZ_PER_GRAM
        else:
            mark = reference["price"]
        if not math.isfinite(mark) or mark <= 0 or now >= expiry:
            return None
        risk = return_risk_observations(prior, mark, prior_segments=earlier, **thresholds)
        return {"status": "observed", "source_asof": observed.isoformat(), "session_date": session,
                "completed_at": observed.isoformat() if reference is None else None,
                "price": mark, "risk_observations": risk, "valid_until": expiry.timestamp(),
                "paired_prior_count": len(prior) + sum(map(len, earlier)), "current_contiguous_prior_count": len(prior)}
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None


def reference_component(gold, fx, quote, policy, now):
    """Admit a fresh aligned observation, or both independently witnessed closes."""
    from openinvest.utils.quotes import gold_reference_plan_observation

    try:
        legs = {GOLD: _daily_leg(gold, GOLD, now), FX: _daily_leg(fx, FX, now)}
        if any(leg is None for leg in legs.values()):
            return None, None
        reference = gold_reference_plan_observation(quote, now)
        sessions = None
        if reference is not None:
            sessions = {symbol: quote.source_observation["legs"][symbol].get("session_date") for symbol in legs}
            if _live_pair(legs, reference, sessions, now) is None:
                reference = sessions = None
        witness = {"schema": "openinvest.market_witness.v1", "kind": KIND, "source_symbol": GOLD,
                   "price_basis": "futures_fx_reference", "legs": legs, "current_reference": reference, "live_session_dates": sessions,
                   "thresholds": {"tail_probability": policy.risk_tail_probability,
                                  "minimum_samples": policy.risk_min_reference_samples, "lookback": policy.risk_reference_sessions}}
        result = evaluate(witness, now)
        if result is None:
            return None, None
        witness["observation_asof"] = result["source_asof"]
        return result, witness
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None, None
