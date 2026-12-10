"""Daily-return correlation shared by the CLI and MCP."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from itertools import combinations
import math
from typing import Any

import pandas as pd
from yfinance.exceptions import YFDataException, YFTickerMissingError

from openinvest.calc.symbols import is_ticker
from openinvest.services.symbol_map import canonical_symbol
from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS

DEFAULT_CORRELATION_DAYS = 90
MIN_CORRELATION_DAYS = 30
MAX_CORRELATION_DAYS = 365
MAX_CORRELATION_SYMBOLS = 30
MIN_OBSERVATIONS = 20
HIGH_CORRELATION = 0.7


def _daily_returns(frame: pd.DataFrame) -> pd.Series:
    if frame is None or frame.empty or "Close" not in frame:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    close = pd.to_numeric(frame["Close"], errors="coerce")
    close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()
    close = close[~close.index.duplicated(keep="last")].sort_index()
    close = close.where(close.gt(0) & close.lt(math.inf))
    return close.pct_change(fill_method=None).replace([math.inf, -math.inf], math.nan)


def _load_returns(symbol: str, load_history: Callable[[str], pd.DataFrame]) -> tuple[pd.Series, str | None]:
    try:
        return _daily_returns(load_history(symbol)), None
    except YFTickerMissingError:
        return _daily_returns(pd.DataFrame()), "no_daily_prices"
    except (*MARKET_TRANSPORT_ERRORS, YFDataException):
        return _daily_returns(pd.DataFrame()), "market_data_unavailable"


def build_correlation(
    symbols: list[str], load_history: Callable[[str], pd.DataFrame], *,
    start: date | None = None, end: date | None = None, with_market_context: bool = False,
) -> dict[str, Any]:
    """Align each pair on trading dates and require 20 overlapping daily returns."""
    skipped: dict[str, str] = {}
    returns: dict[str, pd.Series] = {}
    for symbol in symbols:
        daily, reason = _load_returns(symbol, load_history)
        window = daily.loc[start:end]
        valid = window.dropna()
        if reason or daily.empty:
            skipped[symbol] = reason or "no_daily_prices"
        elif window.empty:
            skipped[symbol] = "no_daily_prices_in_window"
        elif len(valid) < MIN_OBSERVATIONS:
            skipped[symbol] = "insufficient_returns"
        elif valid.nunique() == 1:
            skipped[symbol] = "constant_returns"
        returns[symbol] = window

    aligned = pd.DataFrame(returns)
    available = aligned.notna().to_numpy(dtype=int)
    samples = pd.DataFrame(available.T @ available, index=symbols, columns=symbols)
    corr = aligned.corr(min_periods=MIN_OBSERVATIONS)
    matrix = {a: {b: round(float(corr.at[a, b]), 3) if pd.notna(corr.at[a, b]) else None
                  for b in symbols} for a in symbols}

    pairs, skipped_pairs = [], []
    for a, b in combinations(symbols, 2):
        n = int(samples.at[a, b])
        if matrix[a][b] is None:
            reason = "insufficient_overlap" if n < MIN_OBSERVATIONS else "undefined_correlation"
            skipped_pairs.append({"a": a, "b": b, "samples": n, "reason": reason})
        else:
            pairs.append({"a": a, "b": b, "samples": n, "correlation": float(corr.at[a, b])})
    pairs.sort(key=lambda pair: abs(pair["correlation"]), reverse=True)
    alerts = [{**pair, "correlation": round(pair["correlation"], 3)} for pair in pairs
              if abs(pair["correlation"]) >= HIGH_CORRELATION]
    strongest = {**pairs[0], "correlation": round(pairs[0]["correlation"], 3)} if pairs else None
    out = {
        "status": "ok" if pairs else "insufficient_data", "symbols": symbols,
        "correlation_matrix": matrix, "strongest_pair": strongest,
        "high_correlation_pairs": alerts, "high_correlation_threshold": HIGH_CORRELATION,
        "min_pairwise_samples": MIN_OBSERVATIONS, "n_trading_days": len(aligned.dropna(how="all")),
        "per_symbol_days": {a: int(samples.at[a, a]) for a in symbols},
        "pairwise_samples": {a: {b: int(samples.at[a, b]) for b in symbols} for a in symbols},
        "skipped_symbols": skipped, "skipped_pairs": skipped_pairs,
    }
    if not pairs:
        out["reason"] = "fewer_than_two_symbols" if len(symbols) < 2 else "no_valid_pairs"
    if with_market_context and pairs:
        out.update(_market_context(aligned, load_history))
    return out


def _market_context(returns: pd.DataFrame, load_history: Callable[[str], pd.DataFrame]) -> dict[str, Any]:
    import yfinance as yf

    sectors, macro = {}, {}
    for symbol in returns.columns:
        try:
            info = yf.Ticker(symbol).info or {}
        except (*MARKET_TRANSPORT_ERRORS, YFDataException, YFTickerMissingError):
            info = {}
        sectors[symbol] = {
            "sector": info.get("sector") or info.get("quoteType") or "—",
            "industry": info.get("industry") or "—",
            "name": info.get("longName") or info.get("shortName") or symbol,
        }
    for symbol, label in [("^VIX", "vix"), ("^TNX", "tnx"), ("USDCNY=X", "usdcny")]:
        factor, reason = _load_returns(symbol, load_history)
        if not reason and not factor.empty:
            for asset in returns.columns:
                value = returns[asset].corr(factor, min_periods=MIN_OBSERVATIONS)
                if pd.notna(value):
                    macro.setdefault(asset, {})[label] = round(float(value), 3)
    return {"sector_industry": sectors, "macro_correlation": macro}


def build_portfolio_correlation(symbols: list[str] | None, days: int) -> dict[str, Any]:
    from openinvest.core.portfolio_manager import MemoryNotInitialized, PortfolioManager
    from openinvest.utils.eastmoney_fund import canonical_fund_symbol
    from openinvest.utils.exchange_fee import get_history_data

    if type(days) is not int or not MIN_CORRELATION_DAYS <= days <= MAX_CORRELATION_DAYS:
        return {"status": "error", "reason": "days_out_of_range"}
    if symbols is None:
        try:
            pm = PortfolioManager()
        except MemoryNotInitialized:
            return {"status": "needs_setup", "reason": "ledger_not_initialized"}
        candidates = [*pm.holdings, *(pm.strategy.get("target_assets") or [])]
        symbols = [canonical_fund_symbol(row["symbol"]) if row.get("kind") == "fund"
                   else canonical_symbol(row["symbol"]) for row in candidates if is_ticker(row.get("symbol"))]
    elif (not isinstance(symbols, list) or len(symbols) > MAX_CORRELATION_SYMBOLS
          or any(not isinstance(s, str) or not is_ticker(s.strip()) for s in symbols)):
        return {"status": "error", "reason": "invalid_symbols"}

    unique = list(dict.fromkeys(canonical_symbol(s) for s in symbols))
    end = date.today()
    start = end - timedelta(days=days - 1)
    load_history = lambda symbol: get_history_data(symbol, "2y")
    out = build_correlation(unique[:MAX_CORRELATION_SYMBOLS], load_history, start=start, end=end)
    out["skipped_symbols"].update(dict.fromkeys(unique[MAX_CORRELATION_SYMBOLS:], "symbol_limit"))
    return {**out, "days": days, "start": start.isoformat(), "end": end.isoformat()}
