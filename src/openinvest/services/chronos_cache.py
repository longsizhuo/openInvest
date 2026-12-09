"""Read-only Chronos-Bolt intervals from validated completed daily closes."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from functools import cache as memoize
from hashlib import sha256
from typing import NamedTuple

import numpy as np
import pandas as pd
from yfinance.exceptions import YFException, YFTickerMissingError

from openinvest.calc.research_distribution import TRAINING_BARS, TRAINING_LABELS
from openinvest.calc.research_evaluation import (
    CHRONOS_CUTOFF_BOUND, CHRONOS_REPO, CHRONOS_REVISION, HORIZONS, MIN_OOS, PRICE_OOS_START,
    forecast_calibration,
)
from openinvest.services.market_cache import MarketCache, utc_now
from openinvest.services.symbol_map import normalize_symbol
from openinvest.utils.market_observation import history_observation, provider_metadata, utc_time
from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS

log = logging.getLogger(__name__)
CHRONOS_CACHE_SOURCE = "chronos_cache"
_SOURCE = "chronos_bolt"
_MISSING = "chronos_bolt_missing"
_NEGATIVE_TTL = timedelta(days=1)
_CACHE_ERRORS = (sqlite3.Error, OSError, json.JSONDecodeError)
_HISTORY_ERRORS = (*MARKET_TRANSPORT_ERRORS, YFException, ValueError, TypeError, KeyError, AttributeError)
_LISTING = re.compile(r"\^?[A-Z0-9][A-Z0-9._=+-]*", re.ASCII)
_CURRENCY = re.compile(r"[A-Za-z]{3}")


class _UnusableHistory(ValueError):
    """Daily input could not qualify for inference."""


class ChronosLookup(NamedTuple):
    status: str
    reason: str | None = None
    record: dict | None = None

    def summary(self) -> dict:
        info = {"status": self.status}
        if self.reason:
            info["reason"] = self.reason
        if self.record:
            info["last_closed_bar_date"] = self.record["descriptive_risk"]["last_closed_bar_date"]
        return info

    def research_view(self, symbol: str) -> dict | None:
        if self.record is None:
            return None
        return {
            "source": CHRONOS_CACHE_SOURCE, "bundle_ref": None, "symbol": symbol, "status": "available",
            "use": "advice", "as_of": self.record["descriptive_risk"]["generated_at_utc"],
            "currency": self.record["currency"], "price_basis": self.record["price_basis"],
            "input_as_of": self.record["input_as_of"], "descriptive_risk": self.record["descriptive_risk"],
            "trade_authorized": False, "parameters": {},
        }


def _cache_symbol(symbol: str, kind: str | None) -> str:
    symbol = normalize_symbol(symbol)
    # A legacy six-digit off-exchange fund is a NAV series, not an exchange listing.
    if str(kind).lower() == "fund" and len(symbol) == 6 and symbol.isdecimal():
        return f"FUND:{symbol}"
    return symbol


def _cached(cache: MarketCache, symbol: str, at: datetime, *, bar_date: str | None = None) -> ChronosLookup:
    # Keep invalidations visible beyond their retry windows so older bands cannot resurface.
    missing = cache.latest(_MISSING, sha256(symbol.encode()).hexdigest(), CHRONOS_REVISION,
                           at=at, include_expired=True)
    if missing is not None:
        retry_at = missing.value.get("retry_at", missing.expires_at)
        if at.timestamp() < retry_at:
            return ChronosLookup("negative_hit", missing.value["reason"])
    record = cache.latest(_SOURCE, symbol, CHRONOS_REVISION, at=at, scope_prefix=bar_date,
                          after=missing.stored_at if missing else None)
    return ChronosLookup("hit", record=record.value) if record else ChronosLookup("miss")


def lookup_chronos_risk(symbol: str, *, kind: str | None = None, as_of: datetime | None = None,
                        allow_on_demand: bool = False) -> ChronosLookup:
    """Use cache only unless the caller and operator both allow a single-symbol fill."""
    cache = MarketCache()
    key = _cache_symbol(symbol, kind)
    now = utc_now()
    if as_of is not None and (as_of.utcoffset() is None or as_of > now):
        raise ValueError("Chronos cache lookup requires a timezone-aware as_of no later than now")
    fill_enabled = as_of is None and allow_on_demand and os.getenv("OPENINVEST_CHRONOS_ON_DEMAND") == "1"
    try:
        result = _cached(cache, key, as_of or now)
        if result.status == "miss" and fill_enabled:
            return _fill(cache, key, _new_model, refresh=False)
        return result
    except _CACHE_ERRORS as exc:
        log.warning("Chronos cache lookup/fill failed (%s): %s", type(exc).__name__, exc)
        return ChronosLookup("unavailable", "cache_error")


def warm_chronos_cache(symbols) -> dict:
    """Check the latest completed session per symbol and reuse the model within the batch."""
    cache = MarketCache()
    model = memoize(_new_model)
    results = {}
    for symbol in dict.fromkeys(symbols):
        try:
            results[symbol] = _fill(cache, _cache_symbol(symbol, None), model, refresh=True).summary()
        except _CACHE_ERRORS as exc:
            log.warning("Chronos cache fill failed (%s): %s", type(exc).__name__, exc)
            results[symbol] = ChronosLookup("unavailable", "cache_error").summary()
    return results


def _new_model():
    from openinvest.services.research_price_models import PriceModels

    return PriceModels((_SOURCE,))


def _fill(cache, symbol, model, *, refresh):
    key = sha256(symbol.encode()).hexdigest()
    with cache.fill_lock(_SOURCE, key, CHRONOS_REVISION):
        cached = _cached(cache, symbol, utc_now())
        if cached.status == "negative_hit" or (cached.status == "hit" and not refresh):
            return cached
        try:
            close, input_as_of, currency, basis = _daily_closes(symbol)
        except _UnusableHistory as exc:
            reason = str(exc)
            observed = utc_now()
            marker = {"reason": reason, "retry_at": (observed + _NEGATIVE_TTL).timestamp()}
            # Unsupported private labels are represented only by their digest.
            cache.put(_MISSING, key, marker, scope=observed.isoformat(timespec="microseconds"),
                      revision=CHRONOS_REVISION, at=observed)
            return ChronosLookup("negative_cached", reason)
        except _HISTORY_ERRORS as exc:
            log.warning("Chronos daily history unavailable (%s)", type(exc).__name__)
            return ChronosLookup("unavailable", "history_source_error")

        bar_date = close.index[-1].date().isoformat()
        matching = _cached(cache, symbol, utc_now(), bar_date=bar_date)
        if matching.status != "miss":
            return matching
        try:
            windows = _risk_windows(model(), close, input_as_of)
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            log.warning("Chronos-Bolt inference unavailable (%s): %s", type(exc).__name__, exc)
            return ChronosLookup("unavailable", "model_error")
        source = {"provider": "yfinance", "symbol": symbol, "currency": currency, "price_basis": basis}
        source_bytes = json.dumps({
            **source, "bars": [(day.date().isoformat(), value) for day, value in close.items()],
        }, sort_keys=True, allow_nan=False).encode()
        generated = utc_now()
        record = {
            "currency": currency, "price_basis": basis, "input_as_of": input_as_of,
            "descriptive_risk": {
                "kind": "descriptive_risk", "model": "Chronos-Bolt", "unit": "simple_return_fraction",
                "nominal_coverage": 0.8, "windows": windows, "last_closed_bar_date": bar_date,
                "generated_at_utc": generated.isoformat(), "source": source,
                "source_fingerprint": sha256(source_bytes).hexdigest(),
                "model_repo": CHRONOS_REPO, "model_revision": CHRONOS_REVISION,
                "calibration_method": "nonoverlapping_rolling_origins_on_retrieved_daily_vintage",
            },
        }
        # Keep the previous vintage queryable when the same bar is revalidated after an invalidation.
        scope = f"{bar_date}/{generated.isoformat(timespec='microseconds')}"
        cache.put(_SOURCE, symbol, record, scope=scope, revision=CHRONOS_REVISION, at=generated)
        return ChronosLookup("warmed", record=record)


def _daily_closes(symbol):
    import yfinance as yf

    if not _LISTING.fullmatch(symbol):
        raise _UnusableHistory("no_daily_history")
    ticker = yf.Ticker(symbol)
    try:
        frame = ticker.history(period="5y", interval="1d", auto_adjust=False, keepna=True, raise_errors=True, timeout=10)
    except YFTickerMissingError as exc:
        raise _UnusableHistory("no_daily_history") from exc
    if frame is None or len(frame.index) == 0:
        raise _UnusableHistory("no_daily_history")
    if (not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans
            or not frame.columns.is_unique or "Close" not in frame):
        raise _UnusableHistory("invalid_bars")
    frame = frame.sort_index()
    metadata = provider_metadata(ticker)
    received = utc_now()
    currency = metadata.get("currency")
    if (normalize_symbol(metadata.get("symbol")) != symbol
            or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)):
        raise _UnusableHistory("no_daily_history")
    # Only use provider completion evidence. Prices in current, unfinished bars
    # are excluded before checking the series, even if the provider sends NaNs.
    observation = history_observation(frame.rename(columns={"Close": "raw_close"}), metadata=metadata, now=received)
    zone = observation["exchange_timezone"]
    dates = frame.index if frame.index.tz is None or zone is None else frame.index.tz_convert(zone).tz_localize(None)
    dates = dates.normalize()
    if not dates.is_unique:
        raise _UnusableHistory("invalid_bars")
    completed = pd.to_datetime(observation["completed_session_dates"])
    if completed.empty and zone and observation["instrument_type"] in ("EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY"):
        # The publisher may already report the next regular session before it
        # starts. Earlier exchange dates of these daily bars have fully elapsed.
        period = (metadata.get("currentTradingPeriod") or {}).get("regular") or {}
        opens, closes = utc_time(period.get("start")), utc_time(period.get("end"))
        if opens is not None and closes is not None and received < opens < closes:
            exchange_today = pd.Timestamp(received).tz_convert(zone).tz_localize(None).normalize()
            completed = dates[dates < exchange_today]
    frame = frame.set_axis(dates).loc[dates.isin(completed)]
    if frame.empty or frame.index[-1] <= pd.Timestamp(CHRONOS_CUTOFF_BOUND).tz_localize(None):
        raise _UnusableHistory("no_daily_history")
    columns = frame.columns.intersection(("Open", "High", "Low", "Close", "Adj Close"))
    for col in columns:
        dtype = frame[col].dtype
        if not pd.api.types.is_float_dtype(dtype) and not pd.api.types.is_integer_dtype(dtype):
            raise _UnusableHistory("invalid_bars")
    prices = frame[columns].to_numpy(dtype=float, na_value=np.nan)
    fp32 = np.finfo(np.float32)
    if not np.isfinite(prices).all() or (prices < fp32.tiny).any() or (prices > fp32.max).any():
        raise _UnusableHistory("invalid_bars")
    if len(frame) < TRAINING_LABELS:
        raise _UnusableHistory("insufficient_history")
    adjusted = "Adj Close" in frame
    close = frame["Adj Close" if adjusted else "Close"].astype(float)
    return close, received.isoformat(), currency, "adjusted_close" if adjusted else "raw_close"


def _risk_windows(model, close, received):
    dates = close.index
    latest = len(dates) - 1
    horizons_at = {latest: list(HORIZONS)}
    samples = {horizon: [] for horizon in HORIZONS}
    start = pd.Timestamp(PRICE_OOS_START).tz_localize(None)
    for horizon, pairs in samples.items():
        span = pd.Timedelta(horizon)
        endpoint = latest
        for _ in range(MIN_OOS):
            origin = dates.searchsorted(dates[endpoint] - span, side="right") - 1
            if origin < TRAINING_LABELS - 1 or dates[origin] < start:
                break
            outcome = dates.searchsorted(dates[origin] + span)
            pairs.append((origin, outcome))
            horizons_at.setdefault(origin, []).append(horizon)
            endpoint = origin

    inputs = [(close.iloc[:i + 1], dates[max(0, i + 1 - TRAINING_BARS):i + 1], horizons)
              for i, horizons in horizons_at.items()]
    forecasts = dict(zip(horizons_at, model.chronos_quantiles_batch(inputs), strict=True))
    windows = {}
    for horizon, pairs in samples.items():
        forecast = forecasts[latest][horizon]
        if forecast is None or forecast["p10"] >= forecast["p90"]:
            raise ValueError(f"no non-degenerate Chronos-Bolt band for {horizon}")
        scored = [(origin, end, forecasts[origin][horizon]) for origin, end in pairs
                  if forecasts[origin][horizon] is not None]
        realized = np.array([close.iat[end] / close.iat[origin] - 1 for origin, end, _ in scored])
        calibration = forecast_calibration(realized, (item[2] for item in scored)) if scored else {}
        windows[horizon] = {
            **{key: forecast[key] for key in ("p10", "p90", "session_step")}, "context_n": forecast["n"],
            "oos_n": len(scored), "coverage": calibration.get("coverage"), "brier": calibration.get("brier"),
            "last_outcome_available_at": received if scored else None,
            "last_outcome_bar_date": dates[scored[0][1]].date().isoformat() if scored else None,
        }
    return windows
