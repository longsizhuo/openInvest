from dataclasses import asdict

import numpy as np
import pandas as pd
import pytest
from sklearn.covariance import LedoitWolf

from openinvest.calc.regime_probability import calibrate_profile, compute_regime_return_frame
from openinvest.calc.research_distribution import CALIBRATION, compute_research_fields
from openinvest.calc.research_evaluation import forecast_qualified, strategy_qualified
from openinvest.calc.technical_signals import sig_breakout
from openinvest.calc.timeframe_analysis import TIMEFRAME_SESSIONS
from openinvest.core.config import RegimeConfig


POLICY = {"regime_thresholds": asdict(RegimeConfig()), "periods_per_year": 252, "shrinkage": 0.3}


def history():
    time = pd.date_range("2024-01-01 21:00", periods=530, freq="B", tz="UTC")
    i = np.arange(len(time))
    frames = {}
    for j, symbol in enumerate(["C", "A", "B"], 1):
        prices = 100 * np.exp(0.06 * np.sin(i / 14 + j) + 0.025 * np.sin(i / (3 + j)) + 0.0002 * j * i)
        frames[symbol] = pd.Series(prices, index=time)
    # A shared calendar date alone does not make these simultaneous closes.
    early = time[-40]
    frames["A"] = frames["A"].rename(index={early: early - pd.Timedelta(hours=3)})
    frames["B"] = frames["B"].drop(time[-5])
    return frames


def fit(prices):
    bars = pd.concat([
        pd.DataFrame({"symbol": s, "closed_at": p.index, "available_at": p.index + pd.Timedelta(minutes=1),
                      "close": p.to_numpy()})
        for s, p in prices.items()
    ])
    return compute_research_fields(bars, as_of=bars.available_at.max(), universe_available_at=bars.available_at.min(),
                                   **POLICY)


def test_calibrated_regime_technical_fusion_and_common_interval_risk(monkeypatch):
    prices = history()

    def account_config():
        pytest.fail("public regime classification read the account's overrides")

    monkeypatch.setattr("openinvest.calc.regime.get_thresholds", account_config)
    result = fit(prices)
    assert result["research_audit"]["use"] == "evaluate"
    fields = result["fields"]
    series = prices["A"].copy()
    series.index = series.index.normalize()
    frame = compute_regime_return_frame(series.to_frame("Close"), "A", windows=("5d", "20d", "60d"),
                                        regime_thresholds=POLICY["regime_thresholds"])
    distribution = fields["return_distribution"]["values"]["A"]
    report = result["research_audit"]["assets"]["A"]
    assert report["regime"] == distribution["regime"] == frame["regime"].iat[-1] != "unknown"
    assert {"uptrend", "downtrend"} <= set(frame["regime"])
    assert fields["return_distribution"]["eligibility"]["A"] == "shadow_only"

    for horizon, window in report["windows"].items():
        labels = frame[f"fwd_{horizon}"]
        matched = labels[frame["regime"] == report["regime"]].dropna()
        unconditioned = labels[frame["regime"] != "unknown"].dropna()
        models = window["models"]
        raw = models["raw_regime"]["forecast"]
        calibrated = models["calibrated_regime"]["forecast"]
        external = models["technical_quantile"]["forecast"]
        assert raw["n"] == len(matched)
        assert raw["effective_n"] == max(1, len(matched) // int(horizon[:-1]))

        def stats(returns):
            p10, p50, p90 = returns.quantile([0.1, 0.5, 0.9]) * 100
            return {"effective_n": max(1, len(returns) // int(horizon[:-1])), "n": len(returns),
                    "p10_pct": p10, "median_pct": p50, "p90_pct": p90, "p_below": (returns < 0).mean()}

        expected = calibrate_profile({
            "windows": {horizon: stats(matched)}, "uncond_windows": {horizon: stats(unconditioned)},
        }, **CALIBRATION)["windows"][horizon]
        pct_keys = {"p10": "p10_pct", "p50": "median_pct", "p90": "p90_pct"}
        for key, pct_key in pct_keys.items():
            assert calibrated[key] == pytest.approx(expected[pct_key] / 100)
            assert distribution["windows"][horizon][key] == (calibrated[key] + external[key]) / 2
        assert calibrated["p_below"] == expected["p_below"]
        assert calibrated["p90"] - calibrated["p10"] != pytest.approx(raw["p90"] - raw["p10"])
        assert window["regime_path"]["n"] == len(matched)
        assert window["models"]["blend"]["calibration"]["coverage"] <= 1
        assert window["statistics"]["n_trials"] == 9
        assert {"trend", "mean_reversion", "volatility_target", "breakout"} <= window["statistics"]["trials"].keys()

    assert report["technical"]["positions"]["breakout"] == sig_breakout(series, 50).iat[-1]
    for name, bars in TIMEFRAME_SESSIONS.items():
        assert report["technical"]["timeframe_returns"][name] == series.iat[-1] / series.iat[-1 - bars] - 1

    assets = sorted(prices)
    common = set.intersection(*(set(p.index) for p in prices.values()))
    day = pd.Timedelta(days=1)
    returns = np.array([[prices[s][t] / prices[s][t - day] - 1 for s in assets]
                        for t in sorted(common) if t - day in common])[-504:]
    sample = 252 * np.cov(returns.T)
    baseline = 0.7 * sample + 0.3 * np.diag(np.diag(sample))
    external = LedoitWolf().fit(returns)
    comparison = result["research_audit"]["allocation"]
    assert comparison["ledoit_wolf_shrinkage"] == pytest.approx(external.shrinkage_)
    np.testing.assert_allclose(comparison["models"]["ledoit_wolf"]["covariance"], 252 * external.covariance_)
    covariance = (baseline + 252 * external.covariance_) / 2
    np.testing.assert_allclose(comparison["models"]["blend"]["covariance"], covariance)
    assert fields["annualized_volatility"]["values"] == pytest.approx(dict(zip(assets, np.sqrt(np.diag(sample)))))
    weights = np.array([fields["target_weight"]["values"][s] for s in assets])
    assert sum(weights) == pytest.approx(1)
    contributions = weights * (covariance @ weights)
    np.testing.assert_allclose(contributions / contributions.sum(), [1 / 3] * 3, atol=1e-8)


def test_short_history_retains_risk_and_no_imputed_forecast():
    prices = history()
    result = fit({"A": prices["A"].iloc[:20]})
    asset = result["research_audit"]["assets"]["A"]
    assert asset["regime"] == "unknown"
    assert all(window["models"]["blend"]["forecast"] is None for window in asset["windows"].values())
    assert "return_distribution" not in result["fields"]
    assert result["fields"]["target_weight"]["eligibility"] == {"A": "shadow_only"}
    assert result["fields"]["annualized_volatility"]["values"]["A"] > 0
    prices["B"] = prices["B"].shift(freq="1h")
    with pytest.raises(ValueError, match="two complete intervals"):
        fit(prices)


@pytest.mark.parametrize(("component", "key", "bad"), [
    ("sample", "n", 29),
    ("sample", "eligible_n", 51),
    ("blend_trial", "dsr", 0.95),
    ("blend_trial", "nw_hac_t", 2.0),
    ("blend_trial", "rank_ic", 0.0),
    ("blend_calibration", "coverage", 0.74),
    ("blend_calibration", "brier", 0.20),
    ("conditional_forecast", "effective_n", 9),
])
def test_forecast_promotion_requires_every_prespecified_gate(component, key, bad):
    sample = {"n": 40, "eligible_n": 45}
    blend_trial = {"dsr": 0.96, "nw_hac_t": 2.4, "rank_ic": 0.3}
    blend_calibration = {"coverage": 0.80, "brier": 0.18}
    conditional_forecast = {"effective_n": 10}
    window = {
        "sample": sample, "statistics": {"trials": {"blend": blend_trial}},
        "models": {"blend": {"forecast": {"n": 120}, "calibration": blend_calibration},
                   "calibrated_regime": {"forecast": conditional_forecast},
                   "unconditional": {"calibration": {"brier": 0.20}}},
    }
    assert strategy_qualified(sample, blend_trial) and forecast_qualified(window)
    components = {"sample": sample, "blend_trial": blend_trial, "blend_calibration": blend_calibration,
                  "conditional_forecast": conditional_forecast}
    components[component][key] = bad
    assert not forecast_qualified(window)
