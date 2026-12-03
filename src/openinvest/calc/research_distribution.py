"""Regime-conditional terminal returns and equal-risk reference weights for a public universe."""
from __future__ import annotations

from collections.abc import Mapping
from math import sqrt

import numpy as np
import pandas as pd

from openinvest.calc.portfolio_risk import estimate_covariance
from openinvest.calc.regime_probability import compute_regime_return_frame
from openinvest.calc.risk_budget import solve_risk_budget


HORIZONS = ("5d", "20d", "60d")


def _return_distribution(symbol: str, series: pd.Series, thresholds: dict[str, float]) -> dict:
    prices = series.to_frame("Close")
    # Horizons are measured in calendar dates. An early close on the target date
    # still qualifies. The covariance panel below retains the original instants.
    prices.index = prices.index.tz_convert("UTC").normalize()
    if not prices.index.is_unique or not prices.index.is_monotonic_increasing:
        raise ValueError(f"{symbol}: expected one close per UTC date in ascending order")
    if prices.empty or not np.isfinite(prices["Close"]).all() or (prices["Close"] <= 0).any():
        raise ValueError(f"{symbol}: expected positive finite daily closes")
    frame = compute_regime_return_frame(prices, symbol, windows=HORIZONS, regime_thresholds=thresholds)
    regime = frame["regime"].iat[-1]
    if regime == "unknown":
        raise ValueError(f"{symbol}: insufficient history to classify current regime")
    matches = frame[frame["regime"] == regime]
    windows = {}
    for horizon in HORIZONS:
        observed = matches[f"fwd_{horizon}"].dropna()
        if observed.empty:
            raise ValueError(f"{symbol}: no mature {horizon} observations for {regime}")
        p10, p50, p90 = observed.quantile([0.1, 0.5, 0.9]).tolist()
        windows[horizon] = {"n": len(observed), "p10": p10, "p50": p50, "p90": p90}
    return {"regime": regime, "windows": windows}


def compute_research_fields(
    closes: Mapping[str, pd.Series], *, shrinkage: float, periods_per_year: float,
    regime_thresholds: dict[str, float],
) -> dict:
    """Use daily closes already qualified by observation and availability time.

    Per-symbol quantiles use all mature samples in its latest regime. Risk
    estimates use only simultaneous, 24-hour close-to-close returns in the
    declared currency. Gaps and asynchronous exchange closes are never filled.
    """
    assets = sorted(closes)
    distributions = {s: _return_distribution(s, closes[s], regime_thresholds) for s in assets}
    common = pd.concat([closes[s].rename(s) for s in assets], axis=1, join="inner")
    day = pd.Timedelta(days=1)
    ends = common.index[common.index.isin(common.index + day)]
    returns = common.loc[ends].to_numpy() / common.loc[ends - day].to_numpy() - 1
    covariance = estimate_covariance(
        {"assets": assets, "intervals": [((t - day).isoformat(), t.isoformat()) for t in ends],
         "returns": returns.tolist()},
        {"frequency": "daily", "periods_per_year": periods_per_year, "shrinkage": shrinkage},
    )
    budget = solve_risk_budget(covariance, {s: 1 / len(assets) for s in assets}, {})
    if not budget["converged"]:
        raise ValueError(f"equal risk budget did not converge (residual={budget['residual']})")
    vol = {s: sqrt(covariance["matrix"][i][i]) for i, s in enumerate(assets)}
    return {
        "return_distribution": {"kind": "predictive", "unit": "simple_return_fraction", "values": distributions},
        "annualized_volatility": {"kind": "descriptive_risk", "unit": "fraction_per_sqrt_year", "values": vol},
        "target_weight": {"kind": "predictive", "unit": "fraction", "values": budget["weights"]},
    }
