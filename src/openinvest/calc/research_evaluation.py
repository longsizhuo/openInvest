"""Predeclared statistics and eligibility for signed public research."""
from __future__ import annotations

from typing import NamedTuple

import numpy as np
import pandas as pd

from openinvest.calc.signal_statistics import deflated_sharpe, nw_auto_lag, nw_tstat


HORIZONS = ("5d", "20d", "60d")
QUANTILES = (0.1, 0.5, 0.9)
FORECAST_MODELS = ("unconditional", "raw_regime", "calibrated_regime", "technical_quantile", "blend")
PRICE_MODELS = ("internal_calibrated_regime", "sklearn_quantile", "chronos_bolt", "alpha158_lgbm")
PRICE_OOS_START = "2025-07-01T00:00:00+00:00"
CHRONOS_REPO = "amazon/chronos-bolt-small"
CHRONOS_REVISION = "0e96a1377adca89eebae3bbde4f859dc3b9f4b46"
CHRONOS_CUTOFF_BOUND = "2024-11-26T23:59:59+00:00"  # Amazon's public release date. Exact corpus cutoff undisclosed.
RISK_MODELS = ("diagonal_shrinkage", "ledoit_wolf", "blend")
SIGNAL_FAMILIES = ("trend", "mean_reversion", "volatility_target", "breakout")
PRICE_TRIAL_BUDGET = 1 + len(PRICE_MODELS) + len(SIGNAL_FAMILIES)
MIN_OOS = 30
MIN_OOS_COMPLETENESS = 0.8
MIN_CONDITIONAL_EFFECTIVE_N = 10
COVERAGE_RANGE = (0.75, 0.85)
MIN_BRIER_SKILL = 0.02
MIN_DSR = 0.95
MIN_HAC_T = 2.0
COST_PER_SIDE = 0.0038


class PriceObservation(NamedTuple):
    origin: pd.Timestamp
    available_at: pd.Timestamp
    entry: pd.Timestamp
    terminal_return: float
    executed_return: float
    net_return: float
    positions: dict
    forecasts: dict


def bars_as_of(rows: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    visible = rows.loc[rows["available_at"] <= cutoff]
    return visible[~visible.index.duplicated(keep="last")]


def closes_as_of(rows: pd.DataFrame, cutoff: pd.Timestamp) -> pd.Series:
    return bars_as_of(rows, cutoff)["close"]


def oos_sample(eligible, scored):
    return {"eligible_n": eligible, "n": len(scored),
            "first_origin": scored[0][0].isoformat() if scored else None,
            "last_origin": scored[-1][0].isoformat() if scored else None,
            "last_outcome_available_at": max(row[1] for row in scored).isoformat() if scored else None}


def score_trials(active: pd.DataFrame, signals: pd.DataFrame, outcomes: pd.DataFrame, *, trial_budget=None) -> dict:
    """Score paired nonoverlapping observations using the full predeclared trial count."""
    from scipy.stats import rankdata

    n, n_trials = active.shape
    if trial_budget is not None:
        n_trials = trial_budget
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


def forecast_calibration(realized, forecasts) -> dict:
    from sklearn.metrics import mean_pinball_loss

    p10, p50, p90, p_below = np.array([
        [prediction[key] for key in ("p10", "p50", "p90", "p_below")] for prediction in forecasts
    ]).T
    return {
        "coverage": float(((p10 <= realized) & (realized <= p90)).mean()),
        "brier": float(np.mean((p_below - (realized < 0)) ** 2)),
        "pinball_loss": float(np.mean([
            mean_pinball_loss(realized, prediction, alpha=q)
            for q, prediction in zip(QUANTILES, (p10, p50, p90))
        ])),
    }


def price_model_qualified(window: dict, name: str, *, costs_known: bool) -> bool:
    model = window["models"][name]
    forecast, calibration = model["forecast"], model["calibration"]
    if not costs_known or forecast is None or calibration is None:
        return False
    benchmark = window["models"]["unconditional"]["calibration"]["brier"]
    return (
        (name != "internal_calibrated_regime" or forecast["effective_n"] >= MIN_CONDITIONAL_EFFECTIVE_N)
        and strategy_qualified(window["sample"], window["statistics"]["trials"][name])
        and COVERAGE_RANGE[0] <= calibration["coverage"] <= COVERAGE_RANGE[1]
        and benchmark > 0 and calibration["brier"] <= (1 - MIN_BRIER_SKILL) * benchmark
    )


def price_window_audit(scored, predictions, eligible, *, costs_known: bool) -> dict:
    """Compare all candidates and controls on the same nonoverlapping outcomes."""
    names = (*predictions, *SIGNAL_FAMILIES)
    positions = pd.DataFrame([row.positions for row in scored], columns=names, dtype=float)
    signals = positions.copy()
    for name in predictions:
        signals[name] = [row.forecasts[name]["rank_score"] for row in scored]
    outcomes = pd.DataFrame({name: [row.executed_return for row in scored] for name in names}, dtype=float)
    net = pd.Series([row.net_return for row in scored], dtype=float)
    active = (positions - positions.mean()).mul(net, axis="index")
    realized = np.array([row.terminal_return for row in scored])
    window = {
        "sample": oos_sample(eligible, scored),
        "statistics": score_trials(active, signals, outcomes, trial_budget=PRICE_TRIAL_BUDGET),
        "models": {name: {
            "forecast": forecast,
            "calibration": forecast_calibration(realized, (row.forecasts[name] for row in scored)) if scored else None,
            "mean_active_return": float(active[name].mean()) if scored else None,
        } for name, forecast in predictions.items()},
    }
    for name, model in window["models"].items():
        model["stage"] = field_stage(name in PRICE_MODELS and price_model_qualified(window, name, costs_known=costs_known))
    return window


def field_stage(passed: bool) -> str:
    return "advice_candidate" if passed else "shadow_only"


def allocation_fields(allocation: dict) -> dict:
    weights = allocation["models"]["blend"]["weights"]
    weight_stage = field_stage(strategy_qualified(allocation["sample"], allocation["statistics"]["trials"]["blend"]))
    return {
        "annualized_volatility": {"kind": "descriptive_risk", "unit": "fraction_per_sqrt_year",
                                  "values": allocation["models"]["diagonal_shrinkage"]["annualized_volatility"]},
        "target_weight": {"kind": "predictive", "unit": "fraction", "values": weights,
                          "eligibility": dict.fromkeys(weights, weight_stage)},
    }


def fields_from_audit(audit: dict) -> dict:
    """Project the same signed decision fields at publication and verification."""
    fields = allocation_fields(audit["allocation"])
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


def fields_from_price_audit(audit: dict) -> dict:
    fields = allocation_fields(audit["allocation"]) if audit["allocation"] is not None else {}
    primary = audit["selected_models"][0]
    distributions, stages = {}, {}
    for symbol, asset in audit["assets"].items():
        models = {h: window["models"][primary] for h, window in asset["windows"].items()}
        if asset["regime"] != "unknown" and all(model["forecast"] is not None for model in models.values()):
            distributions[symbol] = {"regime": asset["regime"], "windows": {
                h: {key: model["forecast"][key] for key in ("n", "p10", "p50", "p90")} for h, model in models.items()
            }}
            stages[symbol] = field_stage(all(model["stage"] == "advice_candidate" for model in models.values()))
    if distributions:
        fields["return_distribution"] = {"kind": "predictive", "unit": "simple_return_fraction",
                                         "values": distributions, "eligibility": stages}
    return fields
