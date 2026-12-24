import math

import pytest

from openinvest.calc.portfolio_risk import risk_contributions
from openinvest.calc.risk_budget import scale_to_target_vol, solve_risk_budget


COV = {"assets": ["A", "B"], "matrix": [[0.04, 0], [0, 0.01]]}


def test_diagonal_equal_and_unequal_risk_budgets():
    equal = solve_risk_budget(COV, {"B": 0.5, "A": 0.5}, {})
    assert equal["converged"]
    assert equal["weights"] == pytest.approx({"A": 1 / 3, "B": 2 / 3})
    assert equal["shares"] == pytest.approx({"A": 0.5, "B": 0.5})
    result = solve_risk_budget(COV, {"A": 0.8, "B": 0.2}, {})
    assert result["converged"]
    assert result["weights"] == pytest.approx({"A": 0.5, "B": 0.5})


def test_correlated_hedges_and_zero_budget():
    covariance = {"assets": ["A", "B", "C"],
                  "matrix": [[0.09, -0.03, 0.01], [-0.03, 0.04, 0.01], [0.01, 0.01, 0.01]]}
    budgets = {"C": 0.0, "B": 0.8, "A": 0.2}
    result = solve_risk_budget(covariance, budgets, {})
    assert result["converged"]
    assert result["residual"] <= 1e-8
    assert result["shares"] == pytest.approx(budgets, abs=1e-8)
    assert result == solve_risk_budget(covariance, budgets, {})


def test_budget_caps_report_realized_residual():
    result = solve_risk_budget(COV, {"A": 0.5, "B": 0.5}, {"B": (0.1, 0.4)})
    assert not result["converged"]
    assert result["weights"] == pytest.approx({"A": 0.6, "B": 0.4})
    assert result["active_bounds"] == {"B": "max"}
    assert result["shares"] == pytest.approx({"A": 0.9, "B": 0.1})
    assert result["residual"] == pytest.approx(0.4)


@pytest.mark.parametrize(("budgets", "bounds"), [
    ({"A": 0.8, "B": 0.9}, {}),
    ({"A": -0.1, "B": 1.1}, {}),
    ({"A": 1}, {}),
    ({"A": 0.5, "B": 0.5}, {"C": (0, 1)}),
    ({"A": 0.5, "B": 0.5}, {"A": (0.6, 1), "B": (0.6, 1)}),
    ({"A": 0.5, "B": 0.5}, {"A": (0, 0.4), "B": (0, 0.4)}),
])
def test_invalid_budget_constraints(budgets, bounds):
    with pytest.raises(ValueError):
        solve_risk_budget(COV, budgets, bounds)


def test_zero_variance_cannot_take_positive_risk_budget():
    with pytest.raises(ValueError, match="zero-variance"):
        solve_risk_budget({"assets": ["Z"], "matrix": [[0]]}, {"Z": 1.0}, {})


def test_target_scales_risky_sleeve_into_residual_cash():
    weights = {"A": 0.4, "B": 0.3}
    current_vol = risk_contributions(weights, COV)["volatility"]
    result = scale_to_target_vol(weights, COV, current_vol / 2, {})
    assert result["weights"] == pytest.approx({"A": 0.2, "B": 0.15})
    assert result["cash_weight"] == pytest.approx(0.65)
    assert result["gap"] == pytest.approx(0)
    assert result["volatility"] == pytest.approx(current_vol / 2)


def test_cash_floor_and_leverage_limit_separately():
    weights = {"A": 0.5, "B": 0.0}
    cash_limited = scale_to_target_vol(weights, COV, 0.4, {"min_cash": 0.2})
    assert cash_limited["active_limits"] == ["min_cash"]
    assert cash_limited["volatility"] == pytest.approx(0.16)
    assert cash_limited["gap"] == pytest.approx(0.24)
    leveraged = scale_to_target_vol(weights, COV, 0.4, {"min_cash": -0.5, "max_leverage": 1.3})
    assert leveraged["active_limits"] == ["max_leverage"]
    assert leveraged["volatility"] == pytest.approx(0.26)
    assert leveraged["cash_weight"] == pytest.approx(-0.3)


def test_frozen_fx_cash_in_hedged_portfolio_and_two_possible_scale_factors():
    covariance = {"assets": ["equity", "cash:EUR"], "matrix": [[0.04, -0.016], [-0.016, 0.01]]}
    weights = {"equity": 0.31, "cash:EUR": 0.5}
    # At x=0.1 and x=0.3 the same target is attained on opposite sides of the minimum.
    target = math.sqrt(0.04 * 0.1 ** 2 - 0.016 * 0.1 + 0.0025)
    result = scale_to_target_vol(weights, covariance, target, {"frozen": ["cash:EUR"]})
    assert result["weights"] == pytest.approx({"equity": 0.3, "cash:EUR": 0.5})
    assert result["gap"] == pytest.approx(0)
    # The closest attainable volatility is interior, not the liquidation endpoint.
    minimum = scale_to_target_vol(weights, covariance, 0, {"frozen": ["cash:EUR"]})
    assert minimum["weights"] == pytest.approx({"equity": 0.2, "cash:EUR": 0.5})
    assert minimum["volatility"] == pytest.approx(0.03)
    assert minimum["gap"] == pytest.approx(-0.03)


def test_pending_floor_and_one_way_trade_limits_leave_other_assets_scalable():
    weights = {"A": 0.4, "B": 0.3}
    pending = scale_to_target_vol(weights, COV, 0.03, {"min_weights": {"B": 0.2}})
    assert pending["weights"] == pytest.approx({"A": math.sqrt((0.03**2 - 0.02**2) / 0.04), "B": 0.2})
    assert pending["active_limits"] == ["min_weights:B"]
    sale = scale_to_target_vol(weights, COV, 0, {"no_sell": ["A"]})
    assert sale["weights"] == pytest.approx({"A": 0.4, "B": 0})
    assert sale["active_limits"] == ["no_sell:A"]
    buy = scale_to_target_vol(weights, COV, 0.15, {"no_buy": ["A"], "max_weights": {"B": 0.5}})
    assert buy["weights"] == pytest.approx({"A": 0.4, "B": 0.5})
    assert buy["active_limits"] == ["no_buy:A", "max_weights:B"]


def test_zero_risk_keeps_holdings_and_reports_shortfall():
    covariance = {"assets": ["Z"], "matrix": [[0.0]]}
    result = scale_to_target_vol({"Z": 0.4}, covariance, 0.1, {})
    assert result["weights"] == {"Z": 0.4}
    assert result["gap"] == 0.1


@pytest.mark.parametrize("limits", [
    {"frozen": ["C"]}, {"max_leverage": -1}, {"min_cash": 0.7, "frozen": ["A"]},
    {"min_weights": {"A": 0.9}}, {"no_sales": ["A"]},
])
def test_invalid_scaling_limits(limits):
    with pytest.raises(ValueError):
        scale_to_target_vol({"A": 0.4, "B": 0.3}, COV, 0.08, limits)


def test_frozen_foreign_debt_is_signed_in_covariance_and_absolute_in_leverage():
    covariance = {"assets": ["equity", "cash:EUR"], "matrix": [[0.04, 0.016], [0.016, 0.01]]}
    weights = {"equity": 0.5, "cash:EUR": -0.2}
    result = scale_to_target_vol(weights, covariance, 1, {"frozen": ["cash:EUR"], "max_leverage": 0.9})
    assert result["weights"] == pytest.approx({"equity": 0.7, "cash:EUR": -0.2})
    assert result["active_limits"] == ["max_leverage", "frozen:cash:EUR"]
    assert result["cash_weight"] == pytest.approx(0.5)
    assert result["volatility"] == pytest.approx(math.sqrt(0.04 * 0.7**2 - 2 * 0.016 * 0.14 + 0.01 * 0.04))
    with pytest.raises(ValueError, match="negative risk weights must be frozen"):
        scale_to_target_vol(weights, covariance, 0.1, {})


@pytest.mark.parametrize("budget_a", [0.2, 0.5, 0.8])
def test_nearly_offsetting_sleeves_converge_to_requested_shares(budget_a):
    covariance = {"assets": ["A", "B"], "matrix": [[0.04, -0.019998], [-0.019998, 0.01]]}
    budgets = {"A": budget_a, "B": 1 - budget_a}
    result = solve_risk_budget(covariance, budgets, {})
    assert result["converged"]
    assert result["shares"] == pytest.approx(budgets, abs=1e-8)
    if budget_a == 0.5:
        # For two assets the covariance cross-terms cancel in RC_A − RC_B.
        assert result["weights"] == pytest.approx({"A": 1 / 3, "B": 2 / 3})


def test_box_constrained_search_keeps_better_feasible_maximum_residual():
    covariance = {"assets": ["A", "B", "C"], "matrix": [[1, 0.6, 0.2], [0.6, 1, 0], [0.2, 0, 1]]}
    budgets = dict.fromkeys(covariance["assets"], 1 / 3)
    # Equal weights are feasible. Reducing total squared error can make the
    # largest individual budget error worse than this starting portfolio.
    initial = risk_contributions(budgets, covariance)["shares"]
    initial_residual = max(abs(share - 1 / 3) for share in initial.values())
    result = solve_risk_budget(covariance, budgets, {"C": (1 / 3, 1 / 3)})
    assert not result["converged"]
    assert result["active_bounds"] == {"C": "fixed"}
    assert result["residual"] <= initial_residual + 1e-14


def test_multiple_nearly_offsetting_sleeves_reach_equal_risk():
    covariance = {"assets": ["A", "B", "C"],
                  "matrix": [[1.00001, -2, 0.5], [-2, 4.00001, -1], [0.5, -1, 0.25001]]}
    budgets = dict.fromkeys(covariance["assets"], 1 / 3)
    result = solve_risk_budget(covariance, budgets, {})
    assert result["converged"]
    assert result["shares"] == pytest.approx(budgets, abs=1e-8)


@pytest.mark.parametrize("target", [0.09, 0.15])
def test_foreign_buys_and_sales_exchange_security_risk_for_native_cash_risk(target):
    covariance = {"assets": ["USD-stock", "USD"], "matrix": [[0.04, 0.0025], [0.0025, 0.0025]]}
    result = scale_to_target_vol({"USD-stock": 0.5, "USD": 0.5}, covariance, target,
                                 {"funding_assets": {"USD-stock": "USD"}})
    # Total USD exposure stays 100%. Equity-specific variance is 0.0375.
    stock = math.sqrt((target**2 - 0.0025) / 0.0375)
    assert result["weights"] == pytest.approx({"USD-stock": stock, "USD": 1 - stock})
    assert result["cash_weight"] == pytest.approx(0)
    assert result["volatility"] == pytest.approx(target)


def test_foreign_cash_reserve_stops_its_own_purchases_while_base_sleeve_keeps_scaling():
    covariance = {"assets": ["USD-stock", "USD", "local"],
                  "matrix": [[0.04, 0, 0], [0, 0.0025, 0], [0, 0, 0.04]]}
    limits = {"funding_assets": {"USD-stock": "USD"}, "min_weights": {"USD": 0.02}}
    result = scale_to_target_vol({"USD-stock": 0.20, "USD": 0.05, "local": 0.40}, covariance, 1, limits)
    assert result["weights"] == pytest.approx({"USD-stock": 0.23, "USD": 0.02, "local": 0.75})
    assert result["cash_weight"] == pytest.approx(0)
    assert "funding_floor:USD" in result["active_limits"]


def test_settled_foreign_debt_repayment_frees_gross_leverage():
    covariance = {"assets": ["USD-stock", "USD"], "matrix": [[0.04, 0], [0, 0.0025]]}
    weights = {"USD-stock": 0.6, "USD": -0.2}
    result = scale_to_target_vol(weights, covariance, 1, {"funding_assets": {"USD-stock": "USD"},
                                                          "max_leverage": 0.5})
    assert result["weights"] == pytest.approx({"USD-stock": 0.45, "USD": -0.05})
    assert result["cash_weight"] == pytest.approx(0.6)
    assert result["volatility"] == pytest.approx(math.sqrt(0.04 * 0.45**2 + 0.0025 * 0.05**2))
    capped = scale_to_target_vol(weights, covariance, 1, {"funding_assets": {"USD-stock": "USD"}})
    assert capped["weights"] == pytest.approx(weights)


def test_foreign_sale_proceeds_can_satisfy_total_cash_reserve_without_fx_conversion():
    covariance = {"assets": ["USD-stock", "USD"], "matrix": [[0.04, 0], [0, 0.0025]]}
    result = scale_to_target_vol({"USD-stock": 1, "USD": 0}, covariance, 0.3,
                                 {"funding_assets": {"USD-stock": "USD"},
                                  "cash_reserve_assets": ["USD"], "min_cash": 0.3})
    assert result["weights"] == pytest.approx({"USD-stock": 0.7, "USD": 0.3})
    assert result["cash_weight"] == pytest.approx(0)
    assert "min_cash" in result["active_limits"]
