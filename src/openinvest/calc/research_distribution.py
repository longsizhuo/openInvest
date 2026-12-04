"""Point-in-time forecast comparison for a public close archive."""
from __future__ import annotations

from typing import NamedTuple

import numpy as np
import pandas as pd

from openinvest.calc.market_metrics import compute_metrics
from openinvest.calc.regime_probability import calibrate_profile, compute_regime_return_frame, summarize_path_shape
from openinvest.calc.research_allocation import research_allocation
from openinvest.calc.research_evaluation import (
    COST_PER_SIDE, FORECAST_MODELS, HORIZONS, QUANTILES, SIGNAL_FAMILIES, closes_as_of, fields_from_audit,
    oos_sample, score_trials,
)
from openinvest.calc.technical_signals import sig_breakout, sig_meanrev, sig_trend, sig_voltarget
from openinvest.calc.timeframe_analysis import timeframe_returns


CALIBRATION = {"shrinkage_k": 10.0, "band_gamma": 1.25}
SIGNAL_PARAMETERS = {
    "trend": {"window": 200, "buf": 0.0},
    "mean_reversion": {"window": 20, "z_enter": 1.5},
    "volatility_target": {"window": 20, "target_ann": 0.15},
    "breakout": {"window": 50},
}
TECHNICAL_TIMEFRAMES = ("1-Week", "1-Month", "6-Months")
QUANTILE_ALPHA = 0.002
DIRECTION_MIN_PER_CLASS = 10
TRAINING_LABELS = 120
TRAINING_BARS = 756
OOS_WARMUP_DAYS = 365
REFIT_DAYS = 14


class _ForecastObservation(NamedTuple):
    origin: pd.Timestamp
    available_at: pd.Timestamp
    terminal_return: float
    executed_return: float
    positions: dict
    forecasts: dict


def _technical_features(close, atr_pct, periods_per_year):
    positions = pd.DataFrame({
        "trend": sig_trend(close, **SIGNAL_PARAMETERS["trend"]),
        "mean_reversion": sig_meanrev(close, **SIGNAL_PARAMETERS["mean_reversion"]),
        "volatility_target": sig_voltarget(close, periods_per_year=periods_per_year,
                                           **SIGNAL_PARAMETERS["volatility_target"]),
        "breakout": sig_breakout(close, **SIGNAL_PARAMETERS["breakout"]),
    })
    timeframes = timeframe_returns(close)
    features = pd.concat([timeframes[list(TECHNICAL_TIMEFRAMES)], atr_pct, positions], axis=1)
    return features, timeframes, positions


def _empirical(returns, horizon):
    n = len(returns)
    p10, p50, p90 = np.quantile(returns, QUANTILES) * 100
    return {"n": n, "effective_n": max(1, n // int(horizon[:-1])),
            "p10_pct": float(p10), "median_pct": float(p50), "p90_pct": float(p90),
            "p_below": float((returns < 0).mean())}


def _fractional(stats):
    return {"n": stats["n"], "effective_n": stats["effective_n"],
            "p10": max(-1.0, stats["p10_pct"] / 100), "p50": stats["median_pct"] / 100,
            "p90": stats["p90_pct"] / 100, "p_below": stats["p_below"]}


def _technical_quantiles(features, labels, horizon):
    from sklearn.linear_model import LogisticRegression, QuantileRegressor
    from sklearn.preprocessing import StandardScaler

    rows = features.assign(outcome=labels).dropna()
    y = rows.pop("outcome")
    below = y < 0
    if (len(rows) < TRAINING_LABELS or min(below.sum(), (~below).sum()) < DIRECTION_MIN_PER_CLASS
            or features.iloc[-1].isna().any()):
        return None

    scaler = StandardScaler()
    x = scaler.fit_transform(rows)
    latest = scaler.transform(features.iloc[[-1]])
    direction = LogisticRegression(solver="lbfgs").fit(x, below)
    if direction.n_iter_[0] >= direction.max_iter:
        raise ValueError("downside probability fit reached its iteration limit")
    quantiles = sorted(float(QuantileRegressor(quantile=q, alpha=QUANTILE_ALPHA, solver="highs")
                             .fit(x, y).predict(latest)[0]) for q in QUANTILES)
    probability = float(direction.predict_proba(latest)[0, 1])
    p10, p50, p90 = (max(-1.0, q) for q in quantiles)
    return {"n": len(y), "effective_n": max(1, len(y) // int(horizon[:-1])),
            "p10": p10, "p50": p50, "p90": p90, "p_below": probability}


def _fit(symbol, close, thresholds, periods_per_year):
    close = close.tail(TRAINING_BARS).copy()
    close.index = close.index.normalize()
    frame = compute_regime_return_frame(close.to_frame("Close"), symbol, windows=HORIZONS,
                                        regime_thresholds=thresholds)
    regime = frame["regime"].iat[-1]
    known = frame["regime"] != "unknown"
    conditional = frame[known & (frame["regime"] == regime)]
    features, timeframes, positions = _technical_features(close, frame["atr_pct"], periods_per_year)
    forecasts = {}
    for horizon in HORIZONS:
        labels = frame[f"fwd_{horizon}"]
        all_returns = labels[known].dropna()
        matched = conditional[labels.name].dropna()
        unconditional = raw = calibrated = blend = None
        if len(all_returns):
            baseline = _empirical(all_returns, horizon)
            unconditional = _fractional(baseline)
            if len(matched):
                raw_stats = _empirical(matched, horizon)
                profile = calibrate_profile(
                    {"windows": {horizon: raw_stats}, "uncond_windows": {horizon: baseline}}, **CALIBRATION,
                )
                raw = _fractional(raw_stats)
                calibrated = _fractional(profile["windows"][horizon])
        technical = _technical_quantiles(features, labels, horizon)
        if calibrated is not None and technical is not None:
            blend = {key: (calibrated[key] + technical[key]) / 2 for key in ("p10", "p50", "p90", "p_below")}
            blend.update(n=calibrated["n"], effective_n=calibrated["effective_n"])
        forecasts[horizon] = dict(zip(FORECAST_MODELS, (unconditional, raw, calibrated, technical, blend)))
    return regime, forecasts, conditional, timeframes.iloc[-1], positions.iloc[-1]


def _forecast_audit(rows, predictions, eligible):
    from sklearn.metrics import mean_pinball_loss

    names = (*FORECAST_MODELS, *SIGNAL_FAMILIES)
    positions = pd.DataFrame([row.positions for row in rows], columns=names)
    executed_return = pd.Series([row.executed_return for row in rows], dtype=float)
    net = (1 + executed_return) * (1 - COST_PER_SIDE) ** 2 - 1
    active = (positions - positions.mean()).mul(net, axis="index")
    outcomes = pd.DataFrame({name: executed_return for name in names})
    models = {}
    realized = np.array([row.terminal_return for row in rows])
    for name, forecast in predictions.items():
        calibration = None
        if rows:
            p10, p50, p90, p_below = np.array([
                [row.forecasts[name][key] for key in ("p10", "p50", "p90", "p_below")] for row in rows
            ]).T
            calibration = {
                "coverage": float(((p10 <= realized) & (realized <= p90)).mean()),
                "brier": float(np.mean((p_below - (realized < 0)) ** 2)),
                "pinball_loss": float(np.mean([
                    mean_pinball_loss(realized, quantiles, alpha=q)
                    for q, quantiles in zip(QUANTILES, (p10, p50, p90))
                ])),
            }
        models[name] = {"forecast": forecast, "calibration": calibration}
    return {"sample": oos_sample(eligible, rows), "statistics": score_trials(active, positions, outcomes),
            "models": models}


def _forecast_history(symbol, tape, origins, final_close, thresholds, periods_per_year):
    # First prints mark when outcomes mature. Price legs share the vintage
    # available at maturity, including any adjustments already made by then.
    first_prints = tape[~tape.index.duplicated(keep="first")]
    dates = first_prints.index.normalize()
    scored = {h: [] for h in HORIZONS}
    eligible = dict.fromkeys(HORIZONS, 0)
    previous_exit = dict.fromkeys(HORIZONS)
    for origin in origins:
        close = closes_as_of(tape, origin)
        if len(close) < TRAINING_LABELS:
            continue
        base = close.index[-1]
        entry = first_prints.index.searchsorted(origin, side="right")
        windows = {}
        for horizon in HORIZONS:
            exit_ = dates.searchsorted(base.normalize() + pd.Timedelta(horizon))
            if (exit_ >= len(dates) or entry >= exit_
                    or (previous_exit[horizon] is not None and base < previous_exit[horizon])):
                continue
            previous_exit[horizon] = first_prints.index[exit_]
            eligible[horizon] += 1
            windows[horizon] = exit_
        if not windows:
            continue

        _, forecasts, _, _, positions = _fit(symbol, close, thresholds, periods_per_year)
        if positions.isna().any():
            continue
        for horizon, exit_ in windows.items():
            models = forecasts[horizon]
            if models["blend"] is None:
                continue
            available = max(first_prints["available_at"].iat[entry], first_prints["available_at"].iat[exit_])
            realized = closes_as_of(tape, available)
            price = realized.at[first_prints.index[exit_]]
            sizes = {name: 1 - prediction["p_below"] for name, prediction in models.items()}
            sizes.update(positions.to_dict())
            scored[horizon].append(_ForecastObservation(
                origin, available, price / realized.at[base] - 1,
                price / realized.at[first_prints.index[entry]] - 1, sizes, models,
            ))

    regime, forecasts, conditional, timeframes, positions = _fit(symbol, final_close, thresholds, periods_per_year)
    metrics = compute_metrics(final_close.tail(TRAINING_BARS).to_frame("Close"))
    technical = {"metrics": metrics,
                 "timeframe_returns": {name: float(value) if pd.notna(value) else None
                                       for name, value in timeframes.items()},
                 "positions": {name: float(value) if pd.notna(value) else None
                               for name, value in positions.items()}}
    windows = {h: {**_forecast_audit(scored[h], forecasts[h], eligible[h]),
                   "regime_path": summarize_path_shape(conditional, h)} for h in HORIZONS}
    return {"regime": regime, "technical": technical, "windows": windows}


def compute_research_fields(
    observations: pd.DataFrame, *, as_of: pd.Timestamp, universe_available_at: pd.Timestamp,
    shrinkage: float, periods_per_year: float, regime_thresholds: dict[str, float],
) -> dict:
    """Fit from released vintages and rerun the same fits at earlier decision times."""
    visible = observations.loc[observations["available_at"] <= as_of]
    tapes = {symbol: frame.sort_values(["closed_at", "available_at"]).set_index("closed_at")
             for symbol, frame in visible.groupby("symbol", sort=True)}
    closes = {symbol: closes_as_of(tape, as_of) for symbol, tape in tapes.items()}
    for symbol, close in closes.items():
        if not close.index.normalize().is_unique:
            raise ValueError(f"{symbol}: expected one close per UTC date")
        if not np.isfinite(close).all() or (close <= 0).any():
            raise ValueError(f"{symbol}: expected positive finite daily closes")

    earliest = min(close.index[0] for close in closes.values()).normalize()
    start = max(earliest + pd.Timedelta(days=OOS_WARMUP_DAYS), universe_available_at.ceil("D"))
    origins = pd.date_range(start, as_of, freq=f"{REFIT_DAYS}D", inclusive="left")
    allocation = research_allocation(tapes, closes, origins, shrinkage=shrinkage, periods_per_year=periods_per_year)
    assets = {symbol: _forecast_history(symbol, tapes[symbol], origins, close, regime_thresholds, periods_per_year)
              for symbol, close in closes.items()}

    audit = {"use": "evaluate", "assets": assets, "allocation": allocation}
    return {"fields": fields_from_audit(audit), "research_audit": audit}
