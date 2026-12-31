import json
import math

import numpy as np
import pytest

from openinvest.calc.portfolio_risk import estimate_covariance, risk_contributions


PANEL = {
    "assets": ["B", "A"],
    "intervals": [
        ("2026-01-02T21:00:00Z", "2026-01-09T21:00:00Z"),
        ("2026-01-09T21:00:00Z", "2026-01-16T21:00:00Z"),
        ("2026-01-23T21:00:00Z", "2026-01-30T21:00:00Z"),
    ],
    "returns": [[-.01, -.02], [0, .01], [.01, .01]],
}
POLICY = {"frequency": "weekly", "periods_per_year": 52, "shrinkage": 0.0}


@pytest.mark.parametrize("shrinkage", [0, .25, 1])
def test_annualized_sample_and_diagonal_shrinkage(shrinkage):
    estimated = estimate_covariance(PANEL, {**POLICY, "shrinkage": shrinkage})
    cross = (1 - shrinkage) * .00015
    expected = 52 * np.array([[.0001, cross], [cross, .0003]])
    np.testing.assert_allclose(estimated["matrix"], expected)
    assert estimated["condition_number"] == pytest.approx(np.linalg.cond(expected))
    assert estimated["min_eigenvalue"] == pytest.approx(np.linalg.eigvalsh(expected)[0])
    assert estimated["is_psd"]
    assert estimated["assets"] == ["B", "A"]
    assert estimated["frequency"] == "weekly"
    assert estimated["periods_per_year"] == 52
    assert estimated["shrinkage"] == shrinkage
    assert estimated["n_samples"] == 3
    assert (estimated["start"], estimated["end"]) == ("2026-01-02T21:00:00Z", "2026-01-30T21:00:00Z")


def test_singular_covariance_including_one_asset_is_serializable():
    result = estimate_covariance({**PANEL, "assets": ["A"], "returns": [[.1]] * 3}, POLICY)
    assert result["matrix"] == [[0.0]]
    assert result["condition_number"] is None
    assert result["min_eigenvalue"] == 0.0
    assert result["is_psd"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("change", [
    {"returns": [[.1, .2], [.2, float("nan")], [.3, .2]]},
    {"returns": [[1], [2], [3]]},
    {"assets": ["B", "B"]},
    {"intervals": [("2026-01-09T21:00:00Z", "2026-01-16T21:00:00Z")] * 3},
    {"intervals": [("2026-01-09T21:00:00Z", "2026-01-16T21:00:00Z")], "returns": [[1, 2]]},
])
def test_malformed_panel_fails_without_dropping_or_imputing(change):
    with pytest.raises(ValueError):
        estimate_covariance({**PANEL, **change}, POLICY)


@pytest.mark.parametrize("change", [
    {"periods_per_year": 0}, {"periods_per_year": math.inf},
    {"shrinkage": -.1}, {"shrinkage": 1.1}, {"shrinkage": math.nan}, {"frequency": ""},
])
def test_invalid_estimation_policy(change):
    with pytest.raises(ValueError):
        estimate_covariance(PANEL, {**POLICY, **change})


@pytest.mark.parametrize("intervals", [
    [("2026-01-02", "2026-01-03"), ("2026-01-03", "2026-01-04")],
    [("2026-01-02T21:00:00Z", "2026-01-05T21:00:00Z"), ("2026-01-05T21:00:00Z", "2026-01-06T21:00:00Z")],
])
def test_natural_dates_and_multi_day_gaps_cannot_masquerade_as_daily_samples(intervals):
    with pytest.raises(ValueError, match="intervals"):
        estimate_covariance({"assets": ["B"], "intervals": intervals, "returns": [[.01], [-.01]]},
                            {**POLICY, "frequency": "daily"})


def test_interval_duration_compares_instants_with_different_offsets():
    # 16:00 New York standard time and 21:00 UTC denote the same instant.
    intervals = [("2026-01-02T16:00:00-05:00", "2026-01-03T21:00:00Z"),
                 ("2026-01-03T16:00:00-05:00", "2026-01-04T21:00:00Z")]
    result = estimate_covariance({"assets": ["A"], "intervals": intervals, "returns": [[.01], [-.01]]},
                                 {"frequency": "daily", "periods_per_year": 252, "shrinkage": 0})
    assert result["matrix"][0][0] == pytest.approx(.0002 * 252)


def test_numerical_overflow_cannot_be_reported_as_a_covariance_or_zero_risk():
    with pytest.raises(FloatingPointError):
        estimate_covariance({**PANEL, "assets": ["A"], "returns": [[-1e308], [1e308], [0]]}, POLICY)
    with pytest.raises(FloatingPointError):
        risk_contributions({"A": 1e200}, {"assets": ["A"], "matrix": [[1e200]]})


def test_factor_covariance_accepts_roundoff_asymmetry():
    factors = np.array([[.10, -.12, .4], [.12, .8, -.4], [.42, .04, -.8]])
    variances = np.array([.3, .5, .04])
    weights = np.array([.1, .7, .2])
    covariance = {"assets": ["A", "B", "C"], "matrix": (factors @ np.diag(variances) @ factors.T).tolist()}
    result = risk_contributions(dict(zip(covariance["assets"], weights)), covariance)
    assert result["volatility"] == pytest.approx(math.sqrt(((weights @ factors) ** 2) @ variances))


def test_signed_volatility_contributions_match_hand_calculation():
    # A holds 20% of NAV, B holds 60%, and the remaining 20% is base-currency cash.
    # Euler numerators: A = .2*(.04*.2-.02*.6) = -.0008, B = .6*(-.02*.2+.04*.6) = .012.
    result = risk_contributions({"A": .2, "B": .6},
                                {"assets": ["B", "A"], "matrix": [[.04, -.02], [-.02, .04]]})
    vol = math.sqrt(.0112)
    assert result["volatility"] == pytest.approx(vol)
    assert result["contributions"] == pytest.approx({"A": -.0008 / vol, "B": .012 / vol})
    assert list(result["contributions"]) == ["B", "A"]
    assert sum(result["contributions"].values()) == pytest.approx(vol)
    assert result["shares"] == pytest.approx({"A": -.0008 / .0112, "B": .012 / .0112})


@pytest.mark.parametrize("weights", [{"A": 0, "B": 0}, {"A": -.5, "B": .5}])
def test_zero_volatility_has_undefined_shares(weights):
    result = risk_contributions(weights, {"assets": ["A", "B"], "matrix": [[.04, .04], [.04, .04]]})
    assert result == {"volatility": 0.0, "contributions": {"A": 0.0, "B": 0.0}, "shares": {"A": None, "B": None}}


@pytest.mark.parametrize("weights", [{"A": .5}, {"A": .5, "C": .5}, {"A": .5, "B": math.nan}])
def test_weight_asset_ids_and_finiteness(weights):
    with pytest.raises(ValueError):
        risk_contributions(weights, {"assets": ["A", "B"], "matrix": [[1, 0], [0, 1]]})


@pytest.mark.parametrize("matrix", [[[1]], [[1, .1], [.2, 1]], [[1, 2], [2, 1]]])
def test_rejects_wrong_shape_asymmetry_and_indefiniteness(matrix):
    with pytest.raises(ValueError):
        risk_contributions({"A": .5, "B": .5}, {"assets": ["A", "B"], "matrix": matrix})
