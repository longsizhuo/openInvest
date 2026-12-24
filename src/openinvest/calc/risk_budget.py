"""Long-only risk budgets and annual target volatility on labeled base-currency exposures."""
from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from typing import TypedDict

import numpy as np

from openinvest.calc.portfolio_risk import Covariance, aligned_vector, covariance_array, risk_contributions


class ScaleLimits(TypedDict, total=False):
    min_cash: float
    max_leverage: float
    frozen: Collection[str]
    no_buy: Collection[str]
    no_sell: Collection[str]
    min_weights: Mapping[str, float]
    max_weights: Mapping[str, float]
    funding_assets: Mapping[str, str]
    cash_reserve_assets: Collection[str]


_BUDGET_TOL = 1e-8
_MAX_ITERATIONS = 500


def _project_weights(weights: np.ndarray, low: np.ndarray, high: np.ndarray) -> np.ndarray:
    """Euclidean projection on the box intersected with the fully invested simplex."""
    left, right = min(weights - high), max(weights - low)
    for _ in range(55):
        shift = (left + right) / 2
        projected = np.clip(weights - shift, low, high)
        if projected.sum() > 1:
            left = shift
        else:
            right = shift
    return projected


def solve_risk_budget(
    covariance: Covariance, budgets: Mapping[str, float], bounds: Mapping[str, tuple[float, float]]
) -> dict:
    """Fit Euler variance shares to budget fractions under absolute NAV-weight bounds.

    Start from the diagonal solution and solve the unconstrained risk-budget
    equations with damped Newton steps. If bounds bind, refine the feasible
    weights against the squared share errors. Convergence requires all shares
    to match their budgets within the tolerance.
    Bounds may omit unrestricted assets (0 to 1); all weights sum to one.
    """
    assets = covariance["assets"]
    matrix = covariance_array(covariance)
    budget = aligned_vector(budgets, assets)
    if (budget < 0).any() or not math.isclose(sum(budget), 1.0, rel_tol=0.0, abs_tol=1e-12):
        raise ValueError("risk budgets must be nonnegative and sum to one")
    if set(bounds).difference(assets):
        raise ValueError("weight bounds contain unknown assets")
    low, high = np.asarray([bounds.get(asset, (0.0, 1.0)) for asset in assets], dtype=float).T
    if not (np.isfinite(low).all() and np.isfinite(high).all()
            and (0 <= low).all() and (low <= high).all() and (high <= 1).all()
            and math.fsum(low) <= 1 and math.fsum(high) >= 1):
        raise ValueError("long-only weight bounds must admit a fully invested portfolio")

    variances = np.diag(matrix)
    if ((variances == 0) & (budget > 0)).any():
        raise ValueError("zero-variance assets cannot receive a positive risk budget")
    x = np.sqrt(np.divide(budget, variances, out=np.zeros_like(budget), where=variances > 0))
    initial = x / x.sum()
    # Minimize 0.5 x'Σx − Σ b_i log x_i over positive-budget sleeves.
    # Normalize along the ray first, then use a Newton step in relative units:
    # the Hessian diag(x) Σ diag(x) + diag(b) stays positive definite for
    # nearly offsetting assets. Zero-budget sleeves need no initial exposure.
    positive = budget > 0
    active_matrix = matrix[np.ix_(positive, positive)]
    active_budget = budget[positive]
    active_x = x[positive]
    for iteration in range(_MAX_ITERATIONS):
        terms = active_x * (active_matrix @ active_x)
        variance = math.fsum(terms)
        if variance <= 0 or max(abs(terms / variance - active_budget)) <= _BUDGET_TOL:
            break
        active_x /= math.sqrt(variance)
        scaled = active_x[:, None] * active_matrix * active_x
        gradient = active_x * (active_matrix @ active_x) - active_budget
        hessian = scaled + np.diag(active_budget)
        relative_step = np.linalg.solve(hessian, -gradient)
        # Keep log arguments positive. Backtracking uses the actual objective
        # change, so a tiny budget doesn't throttle every other sleeve's step.
        most_negative = min(relative_step)
        step = min(1.0, -0.99 / most_negative) if most_negative < 0 else 1.0
        slope = gradient @ relative_step
        curvature = relative_step @ scaled @ relative_step
        while step > 1e-16:
            direction = step * relative_step
            change = ((gradient + active_budget) @ direction + 0.5 * step**2 * curvature
                      - active_budget @ np.log1p(direction))
            if change <= 1e-4 * step * slope:
                break
            step *= 0.5
        else:
            break
        active_x *= 1 + direction
    x[positive] = active_x

    def feasible(proportions):
        if (low <= proportions).all() and (proportions <= high).all():
            return proportions
        return _project_weights(proportions, low, high)

    def max_error(weights):
        terms = weights * (matrix @ weights)
        variance = math.fsum(terms)
        return max(abs(terms / variance - budget)) if variance > 0 else math.inf

    # Projection can change risk shares radically near a hedge. Retain the
    # best feasible residual, including the starting portfolio and any later
    # iterate even when least squares reduces a different asset's error.
    w = min((feasible(initial), feasible(x / x.sum())), key=max_error)
    best, residual = w, max_error(w)
    step = 1.0
    for refinement in range(_MAX_ITERATIONS + 1):
        marginal = matrix @ w
        variance = w @ marginal
        if variance <= 0:
            break
        shares = w * marginal / variance
        errors = shares - budget
        if max(abs(errors)) <= _BUDGET_TOL or refinement == _MAX_ITERATIONS:
            break
        jacobian = (np.diag(marginal) + w[:, None] * matrix - 2 * np.outer(shares, marginal)) / variance
        gradient = jacobian.T @ errors
        loss = 0.5 * (errors @ errors)
        # Backtracking only accepts descent on the actual, constrained share objective.
        while step > 1e-16:
            candidate = _project_weights(w - step * gradient, low, high)
            delta = candidate - w
            if max(abs(delta)) <= 1e-15:
                break
            candidate_terms = candidate * (matrix @ candidate)
            candidate_variance = candidate_terms.sum()
            if candidate_variance > 0:
                new_errors = candidate_terms / candidate_variance - budget
                if 0.5 * (new_errors @ new_errors) <= loss + 1e-4 * (gradient @ delta):
                    w = candidate
                    candidate_residual = max(abs(new_errors))
                    if candidate_residual < residual:
                        best, residual = w, candidate_residual
                    step *= 1.5
                    break
            step *= 0.5
        else:
            break
        if max(abs(delta)) <= 1e-15:
            break

    w = best
    weights = dict(zip(assets, w.tolist()))
    result = risk_contributions(weights, covariance)
    residual = (max(abs(result["shares"][s] - budgets[s]) for s in assets)
                if result["volatility"] else None)
    active = {}
    for asset, weight, floor, ceiling in zip(assets, w, low, high):
        if floor == ceiling:
            active[asset] = "fixed"
        elif abs(weight - floor) < 1e-10:
            active[asset] = "min"
        elif abs(weight - ceiling) < 1e-10:
            active[asset] = "max"
    return {
        "weights": weights, "shares": result["shares"], "residual": residual,
        "converged": residual is not None and residual <= _BUDGET_TOL, "iterations": iteration + 1 + refinement,
        "active_bounds": active,
    }


def scale_to_target_vol(
    weights: Mapping[str, float], covariance: Covariance, target: float, limits: ScaleLimits
) -> dict:
    """Scale risky sleeves; base-currency cash is the residual NAV weight.

    FX cash is a separate covariance asset. funding_assets maps each security
    to its settlement cash asset. Trades conserve the combined NAV weight of
    securities and cash in that currency. They cannot create or increase a
    cash debt. Frozen balances without settlement trades retain signed risk.
    min_cash is a floor on base cash plus any named cash_reserve_assets.
    max_leverage caps the sum of absolute weights of all modeled exposures.

    After any cap is reached, other sleeves keep scaling. Within each segment
    variance is quadratic in the common scale. Compare feasible roots and
    extrema; when two portfolios hit the target, choose the smaller trade.
    """
    assets = covariance["assets"]
    matrix = covariance_array(covariance)
    current = aligned_vector(weights, assets)
    if not math.isfinite(target) or target < 0:
        raise ValueError("target volatility must be nonnegative and finite")
    if set(limits).difference(ScaleLimits.__annotations__):
        raise ValueError("unknown target-volatility limit")
    min_cash = limits.get("min_cash", 0.0)
    leverage = limits.get("max_leverage", 1.0)
    if not math.isfinite(min_cash) or min_cash > 1 or not math.isfinite(leverage) or leverage < 0:
        raise ValueError("specify a finite cash floor <= 1 and a finite nonnegative leverage limit")
    frozen = set(limits.get("frozen", ()))
    funding = limits.get("funding_assets", {})
    cash_assets = set(funding.values())
    no_buy = set(limits.get("no_buy", ()))
    no_sell = set(limits.get("no_sell", ()))
    floors, ceilings = limits.get("min_weights", {}), limits.get("max_weights", {})
    reserve_assets = set(limits.get("cash_reserve_assets", ()))
    referenced = (frozen | no_buy | no_sell | reserve_assets | floors.keys() | ceilings.keys()
                  | funding.keys() | cash_assets)
    if referenced.difference(assets) or funding.keys() & cash_assets:
        raise ValueError("trading limits require known assets and distinct securities and funding balances")
    reserve_excluded = np.array([s not in reserve_assets for s in assets])
    if any(w < 0 and s not in frozen | cash_assets for s, w in zip(assets, current)):
        raise ValueError("negative risk weights must be frozen or settlement cash")

    low = np.array([floors.get(s, min(w, 0.0)) for s, w in zip(assets, current)], dtype=float)
    high = np.array([ceilings.get(s, math.inf) for s in assets], dtype=float)
    if not ((np.minimum(current, 0) <= low).all() and (low <= current).all() and (current <= high).all()):
        raise ValueError("asset trading bounds must contain current weights")
    for i, s in enumerate(assets):
        # A settlement balance moves through securities trades only. Other
        # frozen assets are fixed throughout the projection.
        if s in no_sell or (s in frozen and s not in cash_assets):
            low[i] = current[i]
        if s in no_buy or (s in frozen and s not in cash_assets):
            high[i] = current[i]

    positive = np.array([w > 0 and s not in cash_assets for s, w in zip(assets, current)])
    end = max(1.0, leverage / min(current[positive])) if positive.any() else 1.0
    # At a per-asset bound the vector of NAV weights changes slope.
    knots = {0.0, 1.0, end}
    for ratios in (low[positive] / current[positive], high[positive] / current[positive]):
        knots.update(float(r) for r in ratios if 0 < r < end)
    security_knots = sorted(knots)
    groups = []
    for i, cash_asset in enumerate(assets):
        if cash_asset not in cash_assets:
            continue
        members = [j for j, s in enumerate(assets) if funding.get(s) == cash_asset]
        pool = current[i] + math.fsum(current[members])
        # Group security exposure grows piecewise linearly in scale. Invert
        # it at both cash bounds; this currency stops trading when one binds.
        gross = [np.clip(current[members] * k, low[members], high[members]).sum() for k in security_knots]
        first_scale, last_scale = np.interp([pool - high[i], pool - low[i]], gross, security_knots)
        groups.append((i, members, pool, first_scale, last_scale))
        knots.update((first_scale, last_scale))
        if low[i] < 0 < high[i]:
            knots.add(float(np.interp(pool, gross, security_knots)))  # gross leverage changes slope at zero cash

    def settled(scale):
        result = np.clip(current * scale, low, high)
        for i, members, pool, start, stop in groups:
            group_scale = np.clip(scale, start, stop)
            result[members] = np.clip(current[members] * group_scale, low[members], high[members])
            result[i] = pool - math.fsum(result[members])
        return result

    breaks = sorted(knots)
    best, best_vol, best_trade = None, 0.0, math.inf
    for start, stop in zip(breaks, breaks[1:]):
        first, last = settled(start), settled(stop)
        # Remaining NAV funds base cash plus eligible foreign cash reserves.
        # Gross exposure can fall as sales repay an existing FX debt.
        left, right = 0.0, 1.0
        for lhs, rhs, cap in ((math.fsum(first[reserve_excluded]), math.fsum(last[reserve_excluded]), 1 - min_cash),
                              (math.fsum(abs(first)), math.fsum(abs(last)), leverage)):
            if min(lhs, rhs) > cap + 1e-12:
                left = math.inf
                break
            if lhs > cap + 1e-12 and rhs < lhs:
                left = max(left, (cap - lhs) / (rhs - lhs))
            if rhs > cap + 1e-12 and rhs > lhs:
                right = min(right, (cap - lhs) / (rhs - lhs))
        if left > right:
            continue
        change = last - first
        first += left * change
        change *= right - left
        # Parametrize the feasible segment from 0 to 1 (including active caps).
        a = float(change @ matrix @ change)
        b = float(first @ matrix @ change)
        c = float(first @ matrix @ first)
        fractions = [0.0, 1.0]
        if a > 0:
            minimum = -b / a
            fractions.append(minimum)
            discriminant = b * b - a * (c - target * target)
            if discriminant >= 0:
                root = math.sqrt(discriminant) / a
                fractions.extend((minimum - root, minimum + root))
        for fraction in fractions:
            if not 0 <= fraction <= 1:
                continue
            trial = first + fraction * change
            vol = math.sqrt(max(0.0, trial @ matrix @ trial))
            miss, best_miss = abs(target - vol), abs(target - best_vol)
            trade = sum(abs(trial - current))
            same = math.isclose(miss, best_miss, rel_tol=1e-12, abs_tol=1e-15)
            if best is None or (miss < best_miss and not same) or (same and trade < best_trade):
                best, best_vol, best_trade = trial, vol, trade

    if best is None:
        raise ValueError("cash or leverage limit infeasible with frozen holdings and trading limits")
    cash = 1.0 - math.fsum(best)
    active = []
    if math.isclose(cash + math.fsum(best[~reserve_excluded]), min_cash, abs_tol=1e-12):
        active.append("min_cash")
    if math.isclose(math.fsum(abs(best)), leverage, abs_tol=1e-12):
        active.append("max_leverage")
    for i, s in enumerate(assets):
        if s in cash_assets and math.isclose(best[i], low[i], abs_tol=1e-12):
            active.append(f"funding_floor:{s}")
        if s in frozen and s not in cash_assets:
            active.append(f"frozen:{s}")
        else:
            if s in no_buy and math.isclose(best[i], current[i], abs_tol=1e-12):
                active.append(f"no_buy:{s}")
            if s in no_sell and math.isclose(best[i], current[i], abs_tol=1e-12):
                active.append(f"no_sell:{s}")
        if s in floors and math.isclose(best[i], floors[s], abs_tol=1e-12):
            active.append(f"min_weights:{s}")
        if s in ceilings and math.isclose(best[i], ceilings[s], abs_tol=1e-12):
            active.append(f"max_weights:{s}")
    return {"weights": dict(zip(assets, best.tolist())), "cash_weight": cash, "target": target,
            "volatility": best_vol, "gap": target - best_vol, "active_limits": active}


__all__ = ["ScaleLimits", "solve_risk_budget", "scale_to_target_vol"]
