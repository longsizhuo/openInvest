"""Local inference and walk-forward comparison for signed price research."""
from __future__ import annotations

import os
from dataclasses import dataclass
from importlib.metadata import version
from importlib.util import find_spec
from itertools import batched

import numpy as np
import pandas as pd

from openinvest.calc.alpha158 import BAR_FIELDS, alpha158
from openinvest.calc.research_distribution import DIRECTION_MIN_PER_CLASS, TRAINING_BARS, TRAINING_LABELS, _fit
from openinvest.calc.research_evaluation import (
    CHRONOS_CUTOFF_BOUND, CHRONOS_REPO, CHRONOS_REVISION, HORIZONS, PRICE_MODELS, PRICE_OOS_START, QUANTILES,
    PriceObservation, bars_as_of, price_window_audit,
)


CHRONOS_LEVELS = tuple(i / 10 for i in range(1, 10))
CHRONOS_CONTEXT = 2048
LGBM_PARAMETERS = {
    "n_estimators": 64, "max_depth": 4, "num_leaves": 15, "min_child_samples": 30,
    "learning_rate": 0.05, "random_state": 0, "n_jobs": 1, "deterministic": True, "force_col_wise": True,
    "verbosity": -1,
}
RANK_BINS = 5


class ResearchModelsUnavailable(ValueError):
    """An explicitly requested model or its compute device is unavailable."""


class PriceModels:
    def __init__(self, selected, *, device: str | None = None):
        self.selected = tuple(selected)
        if not self.selected or len(set(self.selected)) != len(self.selected) or set(self.selected) - set(PRICE_MODELS):
            raise ValueError(f"specify distinct price models from {', '.join(PRICE_MODELS)}")
        requested_device = os.getenv("OPENINVEST_CHRONOS_DEVICE", "cpu") if device is None else device
        requested_device = requested_device.strip().lower()
        if requested_device not in ("cpu", "cuda", "auto"):
            raise ValueError("Chronos-Bolt device must be cpu, cuda, or auto")
        self.provenance = {name: {} for name in self.selected}
        if "internal_calibrated_regime" in self.selected:
            self.provenance["internal_calibrated_regime"] = {"fit": "conditional_empirical_shrinkage_and_band_expansion"}
        if "sklearn_quantile" in self.selected:
            self.provenance["sklearn_quantile"] = {"fit": "QuantileRegressor(highs)_and_LogisticRegression(lbfgs)",
                                                   "packages": {"scikit-learn": version("scikit-learn")}}
        self.chronos = None
        self.chronos_device = "cpu"
        if "chronos_bolt" in self.selected:
            _require("chronos_bolt", "chronos", "torch")
            if requested_device != "cpu":
                import torch

                if torch.cuda.is_available():
                    self.chronos_device = "cuda"
                elif requested_device == "cuda":
                    raise ResearchModelsUnavailable("Chronos-Bolt requires an available CUDA device")
            self.provenance["chronos_bolt"] = {
                "weights": CHRONOS_REPO, "revision": CHRONOS_REVISION,
                "pretraining_cutoff_upper_bound": CHRONOS_CUTOFF_BOUND,
                "cutoff_basis": "original_public_release; exact_corpus_cutoff_undisclosed",
                "context_bars": CHRONOS_CONTEXT, "device": self.chronos_device, "dtype": "float32",
                "calendar_mapping": "median_matured_session_steps_in_training_tape",
                "p_below": "linear_cdf_between_native_deciles_clipped_to_p10_p90",
                "packages": {name: version(name) for name in ("chronos-forecasting", "torch", "transformers")},
            }
        if "alpha158_lgbm" in self.selected:
            _require("alpha158_lgbm", "lightgbm")
            self.provenance["alpha158_lgbm"] = {
                "factor_set": "Qlib Alpha158DL v0.9.7", "parameters": LGBM_PARAMETERS,
                "objectives": ["quantile", "binary", "lambdarank"],
                "rank_query": "within_asset_calendar_month", "rank_relevance_bins": RANK_BINS,
                "packages": {"lightgbm": version("lightgbm")},
            }

    def forecast(self, symbol, visible, horizons, *, thresholds, periods_per_year):
        """All features and label endpoints are calculated from this one visible vintage."""
        close = visible["close"]
        regime, internal, _, _, positions, frame = _fit(
            symbol, close, thresholds, periods_per_year, horizons=horizons,
            fit_technical="sklearn_quantile" in self.selected,
        )
        by_horizon = {h: {"unconditional": internal[h]["unconditional"]} for h in horizons}
        for name, internal_name in (("internal_calibrated_regime", "calibrated_regime"),
                                    ("sklearn_quantile", "technical_quantile")):
            if name in self.selected:
                for h in horizons:
                    by_horizon[h][name] = internal[h][internal_name]
        if "chronos_bolt" in self.selected:
            predictions = self._chronos_quantiles(close, frame.index, horizons)
            for h in horizons:
                by_horizon[h]["chronos_bolt"] = predictions[h]
        if "alpha158_lgbm" in self.selected:
            factors = alpha158(visible.tail(TRAINING_BARS)).set_axis(frame.index)
            for h in horizons:
                by_horizon[h]["alpha158_lgbm"] = _lightgbm_forecast(factors, frame[f"fwd_{h}"], h)
        for forecasts in by_horizon.values():
            for forecast in forecasts.values():
                if forecast is not None and "rank_score" not in forecast:
                    forecast["rank_score"] = 1 - forecast["p_below"]
        return regime, by_horizon, positions

    def _chronos_quantiles(self, close, training_dates, horizons):
        return self.chronos_quantiles_batch([(close, training_dates, horizons)])[0]

    def chronos_quantiles_batch(self, inputs):
        """Predict independent close prefixes using only the session dates visible in each."""
        predictions = [dict.fromkeys(horizons) for _, _, horizons in inputs]
        active = []
        for index, (close, dates, horizons) in enumerate(inputs):
            if len(close) < TRAINING_LABELS:
                continue
            steps = {}
            for horizon in horizons:
                end = dates.searchsorted(dates + pd.Timedelta(horizon))
                matured = end < len(end)
                if matured.any():
                    steps[horizon] = int(np.ceil(np.median(end[matured] - np.flatnonzero(matured))))
            if steps:
                active.append((index, close.tail(CHRONOS_CONTEXT), steps))
        if not active:
            return predictions
        import torch

        if self.chronos is None:
            from chronos import ChronosBoltPipeline

            self.chronos = ChronosBoltPipeline.from_pretrained(
                CHRONOS_REPO, revision=CHRONOS_REVISION, device_map=self.chronos_device, dtype=torch.float32,
                use_safetensors=True, token=False,
            )
        batch_size = 32 if self.chronos_device == "cuda" else 8
        for batch in batched(active, batch_size):
            contexts = [torch.tensor(close.to_numpy(), dtype=torch.float32) for _, close, _ in batch]
            quantiles, _ = self.chronos.predict_quantiles(
                contexts, prediction_length=max(max(steps.values()) for _, _, steps in batch),
                quantile_levels=list(CHRONOS_LEVELS),
            )
            predictions_cpu = quantiles.detach().cpu().numpy()
            for (index, close, steps), prediction in zip(batch, predictions_cpu, strict=True):
                returns = np.maximum(prediction.astype(float) / close.iat[-1] - 1, -1)
                if not np.isfinite(returns).all():
                    raise ValueError("Chronos-Bolt returned non-finite forecasts")
                for horizon, step in steps.items():
                    values = np.sort(returns[step - 1])
                    # Average quantile levels for identical knots before inverting the CDF.
                    knots, labels = np.unique(values, return_inverse=True)
                    levels = np.bincount(labels, weights=CHRONOS_LEVELS) / np.bincount(labels)
                    predictions[index][horizon] = {
                        "n": len(close), "effective_n": None, "p10": values[0].item(),
                        "p50": values[4].item(), "p90": values[8].item(),
                        "p_below": float(np.interp(0, knots, levels)), "session_step": step,
                    }
        return predictions


def _require(model, *modules):
    if any(find_spec(module) is None for module in modules):
        raise ResearchModelsUnavailable(
            f"{model} requires the research-models extra. Run `uv sync --extra research-models` in the repository."
        )


def _lightgbm_forecast(factors, labels, horizon):
    # Omit the initial partial factor windows, and fit only on realized endpoints.
    y = labels.iloc[60:].dropna()
    below = y < 0
    if len(y) < TRAINING_LABELS or min(below.sum(), (~below).sum()) < DIRECTION_MIN_PER_CLASS:
        return None
    training = factors.loc[y.index].dropna(axis=1, how="all")
    latest = factors.loc[[factors.index[-1]], training.columns]
    quantile_models, direction, ranker = fit_lightgbm(training, y)
    quantiles = sorted(float(model.predict(latest)[0]) for model in quantile_models)
    p10, p50, p90 = (max(-1.0, value) for value in quantiles)
    return {"n": len(y), "effective_n": max(1, len(y) // int(horizon[:-1])), "p10": p10, "p50": p50, "p90": p90,
            "p_below": float(direction.predict_proba(latest)[0, 1]), "rank_score": float(ranker.predict(latest)[0])}


def fit_lightgbm(training, y):
    """Fit quantiles, downside and a within-asset ranking model on mature labels."""
    from lightgbm import LGBMClassifier, LGBMRanker, LGBMRegressor

    quantiles = [LGBMRegressor(objective="quantile", alpha=q, **LGBM_PARAMETERS).fit(training, y) for q in QUANTILES]
    direction = LGBMClassifier(objective="binary", **LGBM_PARAMETERS).fit(training, y < 0)
    queries = y.groupby(y.index.strftime("%Y-%m"), sort=False)
    relevance = np.ceil(queries.rank(pct=True) * RANK_BINS).astype(int) - 1
    ranker = LGBMRanker(objective="lambdarank", **LGBM_PARAMETERS).fit(training, relevance, group=queries.size())
    return quantiles, direction, ranker


@dataclass
class PriceComparison:
    regime: str
    latest: dict
    scored: dict
    eligible: dict
    bar_fields: list[str]
    execution: dict

    def audit(self, *, since=PRICE_OOS_START):
        start = pd.Timestamp(since)
        return {"regime": self.regime, "bar_fields": self.bar_fields, "execution": self.execution, "windows": {
            h: price_window_audit([row for row in self.scored[h] if row.origin >= start], self.latest[h],
                                  sum(origin >= start for origin in self.eligible[h]),
                                  costs_known=self.execution["basis"] != "quoted_spread_only")
            for h in HORIZONS
        }}


def compare_price_models(models, symbol, tape, *, as_of, start_at, thresholds, periods_per_year, execution):
    """Fit at each selected first print. Book the next close and disjoint outcomes per horizon."""
    if "chronos_bolt" in models.selected and as_of <= pd.Timestamp(CHRONOS_CUTOFF_BOUND):
        raise ValueError("Chronos-Bolt as_of must be after the pinned checkpoint's cutoff bound")
    tape = tape.loc[tape["available_at"] <= as_of].sort_values(["closed_at", "available_at"]).set_index("closed_at")
    final = bars_as_of(tape, as_of)
    first = tape[~tape.index.duplicated(keep="first")]
    dates = first.index.normalize()
    if not dates.is_unique or final.empty or not np.isfinite(final["close"]).all() or (final["close"] <= 0).any():
        raise ValueError(f"{symbol}: expected positive finite closes, one session per UTC date")
    quoted = execution["basis"] != "close_fee_schedule"
    if quoted and (not {"bid", "ask"} <= set(tape) or tape[["bid", "ask"]].isna().any().any()):
        raise ValueError(f"{symbol}: quoted execution requires a bid and ask for every visible bar")
    start = max(start_at, pd.Timestamp(PRICE_OOS_START))
    scored, eligible = ({h: [] for h in HORIZONS} for _ in range(2))
    last_exit = dict.fromkeys(HORIZONS)
    for base, origin in first["available_at"].items():
        if origin < start:
            continue
        visible = bars_as_of(tape, origin)
        if len(visible) < TRAINING_LABELS or visible.index[-1] != base:
            continue
        entry = first.index.searchsorted(origin, side="right")
        exits = {}
        for horizon in HORIZONS:
            exit_ = dates.searchsorted(base.normalize() + pd.Timedelta(horizon))
            if entry >= exit_ or exit_ == len(dates) or (last_exit[horizon] is not None and base < last_exit[horizon]):
                continue
            last_exit[horizon] = first.index[exit_]
            eligible[horizon].append(origin)
            exits[horizon] = exit_
        if not exits:
            continue
        _, predictions, controls = models.forecast(
            symbol, visible, exits, thresholds=thresholds, periods_per_year=periods_per_year,
        )
        if controls.isna().any():
            continue
        for horizon, exit_ in exits.items():
            forecasts = predictions[horizon]
            if any(forecast is None for forecast in forecasts.values()):
                continue
            entry_at, exit_at = first.index[entry], first.index[exit_]
            available = max(first["available_at"].iat[entry], first["available_at"].iat[exit_])
            realized = bars_as_of(tape, available)
            end, fill = realized.loc[exit_at], realized.loc[entry_at]
            ask, bid = (fill["ask"], end["bid"]) if quoted else (fill["close"], end["close"])
            net = bid * (1 - execution["sell_fee_rate"]) / (ask * (1 + execution["buy_fee_rate"])) - 1
            positions = {name: 1 - forecast["p_below"] for name, forecast in forecasts.items()}
            positions.update(controls.to_dict())
            scored[horizon].append(PriceObservation(
                origin, available, entry_at, end["close"] / realized.at[base, "close"] - 1,
                end["close"] / fill["close"] - 1, net, positions, forecasts,
            ))
    regime, latest, _ = models.forecast(symbol, final, HORIZONS, thresholds=thresholds, periods_per_year=periods_per_year)
    fields = final.tail(TRAINING_BARS).reindex(columns=BAR_FIELDS).notna().any()
    return PriceComparison(regime, latest, scored, eligible, fields.index[fields].tolist(), execution)
