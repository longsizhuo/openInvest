"""Common-interval risk allocation and vintage-aware OOS comparisons."""
from __future__ import annotations

import numpy as np
import pandas as pd

from openinvest.calc.portfolio_risk import estimate_covariance
from openinvest.calc.research_evaluation import COST_PER_SIDE, RISK_MODELS, closes_as_of, oos_sample, score_trials
from openinvest.calc.risk_budget import solve_risk_budget


DAY = pd.Timedelta(days=1)
MIN_TRAINING_INTERVALS = 60
TRAINING_INTERVALS = 504


def _common_returns(closes):
    common = pd.concat(closes, axis=1, join="inner")
    ends = common.index[common.index.isin(common.index + DAY)]
    returns = common.loc[ends].to_numpy() / common.loc[ends - DAY].to_numpy() - 1
    return pd.DataFrame(returns, index=ends, columns=common.columns)


def _fit_allocations(returns, shrinkage, periods_per_year):
    from sklearn.covariance import LedoitWolf

    assets = returns.columns.tolist()
    baseline = estimate_covariance(
        {"assets": assets, "intervals": [((end - DAY).isoformat(), end.isoformat()) for end in returns.index],
         "returns": returns.to_numpy().tolist()},
        {"frequency": "daily", "periods_per_year": periods_per_year, "shrinkage": shrinkage},
    )
    analytic = LedoitWolf().fit(returns.to_numpy())
    diagonal = np.asarray(baseline["matrix"])
    ledoit_wolf = analytic.covariance_ * periods_per_year
    matrices = (diagonal, ledoit_wolf, (diagonal + ledoit_wolf) / 2)
    budgets = dict.fromkeys(assets, 1 / len(assets))
    models = {}
    for name, matrix in zip(RISK_MODELS, matrices):
        solved = solve_risk_budget({"assets": assets, "matrix": matrix.tolist()}, budgets, {})
        if not solved["converged"]:
            raise ValueError(f"{name} equal risk budget did not converge (residual={solved['residual']})")
        models[name] = {
            "covariance": matrix.tolist(), "weights": solved["weights"],
            "annualized_volatility": dict(zip(assets, np.sqrt(matrix.diagonal()).tolist())),
        }
    return models, float(analytic.shrinkage_)


def research_allocation(tapes, latest, origins, *, shrinkage, periods_per_year, allow_unaligned=False) -> dict | None:
    returns = _common_returns(latest).tail(TRAINING_INTERVALS)
    if allow_unaligned and len(returns) < 2:
        return None
    models, analytic_shrinkage = _fit_allocations(returns, shrinkage, periods_per_year)

    first_prints = {symbol: tape[~tape.index.duplicated(keep="first")] for symbol, tape in tapes.items()}
    realized = _common_returns({symbol: rows["close"] for symbol, rows in first_prints.items()})
    observations = []
    eligible = 0
    previous_end = None
    for origin in origins:
        # Allow an order to enter strictly after the fit, at the start of an
        # observed exact 24h interval in every asset.
        position = realized.index.searchsorted(origin + DAY, side="right")
        if position == len(realized):
            break
        end = realized.index[position]
        if previous_end is not None and end <= previous_end:
            continue
        previous_end = end
        eligible += 1
        training = _common_returns({symbol: closes_as_of(tape, origin) for symbol, tape in tapes.items()})
        training = training.tail(TRAINING_INTERVALS)
        if len(training) < MIN_TRAINING_INTERVALS or (training.nunique() < 2).any():
            continue
        fitted, _ = _fit_allocations(training, shrinkage, periods_per_year)
        start = end - DAY
        available = max(rows.loc[[start, end], "available_at"].max() for rows in first_prints.values())
        settled = [closes_as_of(tape, available).loc[[start, end]] for tape in tapes.values()]
        returns_next = np.array([prices.iat[1] / prices.iat[0] - 1 for prices in settled])
        benchmark = returns_next.mean()
        active, predicted, observed = {}, {}, {}
        for name, model in fitted.items():
            weights = np.array([model["weights"][symbol] for symbol in latest])
            pnl = float(weights @ returns_next)
            active[name] = (pnl - benchmark) * (1 - COST_PER_SIDE) ** 2
            predicted[name] = float(weights @ np.asarray(model["covariance"]) @ weights / periods_per_year)
            observed[name] = pnl ** 2
        observations.append((origin, available, active, predicted, observed))

    active, predicted, observed = (
        pd.DataFrame([row[column] for row in observations], columns=RISK_MODELS, dtype=float)
        for column in (2, 3, 4)
    )
    if observations:
        errors = (predicted - observed).pow(2).mean()
    for name, model in models.items():
        model["oos_variance_mse"] = float(errors[name]) if observations else None
    return {"symbols": list(latest), "training_intervals": len(returns),
            "ledoit_wolf_shrinkage": analytic_shrinkage, "models": models,
            "sample": oos_sample(eligible, observations), "statistics": score_trials(active, predicted, observed)}
