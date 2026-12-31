"""Acquire and qualify the price sentinel's intraday and completed-session inputs."""

from datetime import datetime, timedelta
import logging
import math

import pandas as pd
from yfinance.exceptions import YFTickerMissingError

from openinvest.utils.market_observation import DEFAULT_QUOTE_MAX_AGE
from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS

log = logging.getLogger(__name__)


def transport_failure(symbol, observation, exc):
    error = type(exc).__name__
    log.warning(
        "price_source_unavailable", extra={"symbol": symbol, "observation": observation, "error_type": error}
    )
    return {"status": "failed", "error": error}


def fetch_frames(symbol: str) -> dict:
    """Independent intraday and reported completed-session observations."""
    import yfinance as yf
    from openinvest.utils.market_observation import (
        history_observation,
        provider_metadata,
        frame_observation,
        observation_now,
        utc_time,
    )
    from openinvest.utils.exchange_fee import get_history_data
    from openinvest.utils.market_metrics import compute_metrics
    from openinvest.calc.risk_observations import return_risk_observations
    from openinvest.core.config import load_config

    policy = load_config().event
    empty_risk = {"status": "not_available", "observations": []}
    intra = {
        "status": "unavailable",
        "closes": [],
        "price": None,
        "last_bar_utc": None,
        "risk_observations": empty_risk,
    }
    try:
        ticker = yf.Ticker(symbol)
        bars = ticker.history(period="1d", interval="5m", auto_adjust=True, raise_errors=True)
        meta = provider_metadata(ticker) if bars is not None and not bars.empty else {}
    except YFTickerMissingError as exc:
        bars = None
        intra["error"] = type(exc).__name__
    except MARKET_TRANSPORT_ERRORS as exc:
        bars = None
        intra.update(transport_failure(symbol, "intraday", exc))
    if bars is not None and not bars.empty:
        bars = bars.dropna(subset=["Close"])
        captured = observation_now()
        if not bars.empty:
            stamps = [utc_time(value) for value in bars.index]
            valid = [
                i
                for i, stamp in enumerate(stamps)
                if stamp is not None
                and stamp + timedelta(minutes=5) <= captured
                and math.isfinite(float(bars["Close"].iloc[i]))
            ]
            bars = bars.iloc[valid]
        if not bars.empty:
            source = history_observation(bars, metadata=meta, interval="5m", now=captured)
            stamp = utc_time(bars.index[-1]) + timedelta(minutes=5)
            age = (captured - stamp).total_seconds() / 60
            closes = [float(value) for value in bars["Close"]]
            if len(bars) >= 3 and any(
                (utc_time(bars.index[i]) - utc_time(bars.index[i - 1])).total_seconds() != 300
                for i in range(len(bars) - 2, len(bars))
            ):
                closes = closes[-1:]
            intra = {
                "status": "observed" if 0 <= age <= DEFAULT_QUOTE_MAX_AGE.total_seconds() / 60 else "stale",
                "closes": closes,
                "price": closes[-1],
                "last_bar_utc": stamp,
                "session_date": source["session_date"],
                "source_observation": source,
                "risk_observations": empty_risk,
            }
            source["symbol"] = symbol
            source.update(
                interval_completed=True,
                bar_start=utc_time(bars.index[-1]).isoformat(),
                bar_asof=stamp.isoformat(),
            )
    daily = pd.DataFrame()
    day = {"status": "unavailable", "risk_observations": empty_risk}
    try:
        daily = get_history_data(symbol, "2y")
    except MARKET_TRANSPORT_ERRORS as exc:
        day.update(transport_failure(symbol, "daily", exc))
    else:
        if daily is None:
            daily = pd.DataFrame()
        if not daily.empty:
            daily = daily.dropna(subset=["Close"])
        daily_source = frame_observation(daily)
        complete = (
            set(daily_source.get("completed_session_dates", []))
            if daily_source.get("history_basis_qualified", True)
            else set()
        )
        known = daily[[index.date().isoformat() in complete for index in daily.index]]
        if not daily.empty:
            day = {
                "status": "reference_only",
                "source_observation": daily_source,
                "risk_observations": empty_risk,
            }
        if not known.empty and daily_source.get("price_basis") in ("adjusted_close", "raw_close"):
            current_date = known.index[-1].date().isoformat()
            risk = return_risk_observations(
                known["Close"].iloc[:-1].tolist(),
                float(known["Close"].iloc[-1]),
                tail_probability=policy.risk_tail_probability,
                minimum_samples=policy.risk_min_reference_samples,
                lookback=policy.risk_reference_sessions,
            )
            eligible = bool(daily_source.get("daily_alert_eligible")) and current_date == daily_source.get(
                "session_date"
            )
            day.update(
                status="observed" if eligible else "reference_only",
                price=float(known["Close"].iloc[-1]),
                session_date=current_date,
                completed_at=(daily_source.get("completion_ends") or {}).get(current_date),
                risk_observations=risk,
                return_reference={
                    "source_observation": daily_source,
                    "current_session_excluded": True,
                    "prior_max_session_date": known.index[-2].date().isoformat() if len(known) > 1 else None,
                    "observations": risk.get("observations", []),
                },
            )
        if intra["status"] == "observed":
            session = intra["session_date"]
            prior = (
                known[known.index.date < datetime.fromisoformat(session).date()] if not known.empty else known
            )
            intra["atr_pct"] = compute_metrics(prior).get("atr_pct") if not prior.empty else None
            if (
                not prior.empty
                and intra.get("source_observation", {}).get("session_label_basis") == "provider_period"
            ):
                intra["risk_observations"] = return_risk_observations(
                    prior["Close"].tolist(),
                    intra["price"],
                    tail_probability=policy.risk_tail_probability,
                    minimum_samples=policy.risk_min_reference_samples,
                    lookback=policy.risk_reference_sessions,
                )
            intra["return_reference"] = {
                "source_observation": daily_source,
                "current_session_excluded": True,
                "prior_max_session_date": prior.index[-1].date().isoformat() if not prior.empty else None,
                "atr_pct": intra["atr_pct"],
                "observations": intra["risk_observations"].get("observations", []),
            }
        if daily.attrs.get("yf_fetch_failed") or daily_source.get("fetch_status") == "failed":
            day.update(status="failed", error="history_refresh_failed")
    return {"intraday": intra, "daily": day, "daily_frame": daily}
