from dataclasses import asdict

import numpy as np
import pandas as pd
import pytest

from openinvest.calc.regime_probability import compute_regime_return_frame
from openinvest.calc.research_distribution import compute_research_fields
from openinvest.core.config import RegimeConfig


POLICY = {"regime_thresholds": asdict(RegimeConfig()), "periods_per_year": 252, "shrinkage": 0.3}


def history():
    time = pd.date_range("2024-01-01 21:00", periods=620, freq="B", tz="UTC")
    i = np.arange(len(time))
    trend = np.where(i // 120 % 2, -0.003, 0.003)
    frames = {}
    for j, symbol in enumerate(["C", "A", "B"], 1):
        prices = 100 * np.exp(np.cumsum(trend * j + 0.004 * np.sin(i / j)))
        frames[symbol] = pd.Series(prices, index=time)
    # A shared calendar date alone does not make these simultaneous closes.
    early = time[-40]
    frames["A"] = frames["A"].rename(index={early: early - pd.Timedelta(hours=3)})
    frames["B"] = frames["B"].drop(time[-5])
    return frames


def test_conditional_calendar_day_quantiles_and_common_interval_risk(monkeypatch):
    prices = history()

    def account_config():
        pytest.fail("public regime classification read the account's regime overrides")

    monkeypatch.setattr("openinvest.calc.regime.get_thresholds", account_config)
    fields = compute_research_fields(prices, **POLICY)
    series = prices["A"].copy()
    series.index = series.index.normalize()
    regimes = compute_regime_return_frame(
        series.to_frame("Close"), "A", windows=(), regime_thresholds=POLICY["regime_thresholds"],
    )["regime"]
    distribution = fields["return_distribution"]["values"]["A"]
    assert distribution["regime"] == regimes.iat[-1] != "unknown"
    assert {"uptrend", "downtrend"} <= set(regimes)
    for days in (5, 20, 60):
        returns = []
        for start, (date, regime) in enumerate(regimes.items()):
            end = series.index.searchsorted(date + pd.Timedelta(days=days))
            if regime == distribution["regime"] and end < len(series):
                returns.append(series.iat[end] / series.iat[start] - 1)
        window = distribution["windows"][f"{days}d"]
        assert window["n"] == len(returns)
        np.testing.assert_allclose([window["p10"], window["p50"], window["p90"]],
                                   np.quantile(returns, [0.1, 0.5, 0.9]))

    assets = sorted(prices)
    common = set.intersection(*(set(p.index) for p in prices.values()))
    day = pd.Timedelta(days=1)
    returns = [[prices[s][t] / prices[s][t - day] - 1 for s in assets] for t in sorted(common) if t - day in common]
    sample = 252 * np.cov(np.array(returns).T)
    covariance = 0.7 * sample + 0.3 * np.diag(np.diag(sample))
    assert fields["annualized_volatility"]["values"] == pytest.approx(dict(zip(assets, np.sqrt(np.diag(sample)))))
    weights = np.array([fields["target_weight"]["values"][s] for s in assets])
    assert sum(weights) == pytest.approx(1)
    contributions = weights * (covariance @ weights)
    np.testing.assert_allclose(contributions / contributions.sum(), [1 / 3] * 3, atol=1e-8)


def test_immature_regime_labels_and_asynchronous_risk_panel_fail():
    prices = history()
    with pytest.raises(ValueError, match="insufficient history"):
        compute_research_fields({"A": prices["A"].iloc[:20]}, **POLICY)
    with pytest.raises(ValueError, match="no mature .* observations"):
        compute_research_fields({"A": prices["A"].iloc[:122]}, **POLICY)
    prices["B"] = prices["B"].shift(freq="1h")
    with pytest.raises(ValueError, match="two complete intervals"):
        compute_research_fields(prices, **POLICY)
