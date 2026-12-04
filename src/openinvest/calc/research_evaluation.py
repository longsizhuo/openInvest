"""Predeclared statistics and eligibility for public research schema v3."""
from __future__ import annotations

import numpy as np
import pandas as pd

from openinvest.calc.signal_statistics import deflated_sharpe, nw_auto_lag, nw_tstat


HORIZONS = ("5d", "20d", "60d")
QUANTILES = (0.1, 0.5, 0.9)
FORECAST_MODELS = ("unconditional", "raw_regime", "calibrated_regime", "technical_quantile", "blend")
RISK_MODELS = ("diagonal_shrinkage", "ledoit_wolf", "blend")
SIGNAL_FAMILIES = ("trend", "mean_reversion", "volatility_target", "breakout")
MIN_OOS = 30
MIN_OOS_COMPLETENESS = 0.8
MIN_CONDITIONAL_EFFECTIVE_N = 10
COVERAGE_RANGE = (0.75, 0.85)
MIN_BRIER_SKILL = 0.02
MIN_DSR = 0.95
MIN_HAC_T = 2.0
COST_PER_SIDE = 0.0038


def closes_as_of(rows: pd.DataFrame, cutoff: pd.Timestamp) -> pd.Series:
    visible = rows.loc[rows["available_at"] <= cutoff, "close"]
    return visible[~visible.index.duplicated(keep="last")]


def oos_sample(eligible, scored):
    return {"eligible_n": eligible, "n": len(scored),
            "first_origin": scored[0][0].isoformat() if scored else None,
            "last_origin": scored[-1][0].isoformat() if scored else None,
            "last_outcome_available_at": max(row[1] for row in scored).isoformat() if scored else None}


def score_trials(active: pd.DataFrame, signals: pd.DataFrame, outcomes: pd.DataFrame) -> dict:
    """Score paired nonoverlapping observations using the full predeclared trial count."""
    from scipy.stats import rankdata

    n, n_trials = active.shape
    volatility = active.std()
    sharpe = active.mean() / volatility.where(volatility > 0)
    valid_sharpe = sharpe.dropna()
    sharpe_std = float(valid_sharpe.std()) if len(valid_sharpe) > 1 else None
    skewness = active.skew()
    kurtosis = active.kurt() + 3
    lag = nw_auto_lag(n)
    trials = {}
    for name in active:
        sr, skew, kurt = (
            float(value) if np.isfinite(value) else None
            for value in (sharpe[name], skewness[name], kurtosis[name])
        )
        dsr = None
        if n >= 4 and None not in (sr, sharpe_std, skew, kurt):
            dsr = deflated_sharpe(sr, n, n_trials, sharpe_std, skew=skew, kurt=kurt)

        ic = hac_t = None
        if n >= 3 and signals[name].nunique() > 1 and outcomes[name].nunique() > 1:
            x, y = rankdata(signals[name]), rankdata(outcomes[name])
            # The mean standardized rank product is Spearman's IC. HAC
            # estimates its uncertainty in chronological observation order.
            products = (x - x.mean()) * (y - y.mean()) / (x.std() * y.std())
            ic = float(np.clip(products.mean(), -1, 1))
            if products.std() > 0:
                value = nw_tstat(products, lag)
                hac_t = value if np.isfinite(value) else None
        trials[name] = {"sharpe": sr, "skew": skew, "kurtosis": kurt,
                        "dsr": dsr, "rank_ic": ic, "nw_hac_t": hac_t}
    return {"n_trials": n_trials, "sharpe_std_trials": sharpe_std,
            "nw_lags": lag, "trials": trials}


def strategy_qualified(sample: dict, trial: dict) -> bool:
    return (
        sample["n"] >= MIN_OOS
        and sample["n"] >= sample["eligible_n"] * MIN_OOS_COMPLETENESS
        and trial["dsr"] is not None and trial["dsr"] > MIN_DSR
        and trial["rank_ic"] is not None and trial["rank_ic"] > 0
        and trial["nw_hac_t"] is not None and trial["nw_hac_t"] > MIN_HAC_T
    )


def forecast_qualified(window: dict) -> bool:
    blend = window["models"]["blend"]
    calibration = blend["calibration"]
    if blend["forecast"] is None or calibration is None:
        return False
    benchmark = window["models"]["unconditional"]["calibration"]
    return (
        window["models"]["calibrated_regime"]["forecast"]["effective_n"] >= MIN_CONDITIONAL_EFFECTIVE_N
        and strategy_qualified(window["sample"], window["statistics"]["trials"]["blend"])
        and COVERAGE_RANGE[0] <= calibration["coverage"] <= COVERAGE_RANGE[1]
        and benchmark["brier"] > 0
        and calibration["brier"] <= (1 - MIN_BRIER_SKILL) * benchmark["brier"]
    )


def field_stage(passed: bool) -> str:
    return "advice_candidate" if passed else "shadow_only"


def fields_from_audit(audit: dict) -> dict:
    """Project the same signed decision fields at publication and verification."""
    allocation = audit["allocation"]
    weights = allocation["models"]["blend"]["weights"]
    weight_stage = field_stage(strategy_qualified(allocation["sample"], allocation["statistics"]["trials"]["blend"]))
    fields = {
        "annualized_volatility": {"kind": "descriptive_risk", "unit": "fraction_per_sqrt_year",
                                  "values": allocation["models"]["diagonal_shrinkage"]["annualized_volatility"]},
        "target_weight": {"kind": "predictive", "unit": "fraction", "values": weights,
                          "eligibility": dict.fromkeys(weights, weight_stage)},
    }
    distributions, stages = {}, {}
    for symbol, asset in audit["assets"].items():
        windows = asset["windows"]
        forecasts = {h: window["models"]["blend"]["forecast"] for h, window in windows.items()}
        if all(forecast is not None for forecast in forecasts.values()):
            distributions[symbol] = {"regime": asset["regime"], "windows": {
                h: {key: forecast[key] for key in ("n", "p10", "p50", "p90")} for h, forecast in forecasts.items()
            }}
            stages[symbol] = field_stage(all(forecast_qualified(window) for window in windows.values()))
    if distributions:
        fields["return_distribution"] = {"kind": "predictive", "unit": "simple_return_fraction",
                                         "values": distributions, "eligibility": stages}
    return fields
