"""Annualized covariance and Euler volatility contributions on a common return panel."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import TypedDict

import numpy as np


class ReturnPanel(TypedDict):
    """Simple base-currency returns by interval (two timezone-aware ISO instants) and asset ID."""

    assets: list[str]
    intervals: list[tuple[str, str]]
    returns: list[list[float]]


class CovariancePolicy(TypedDict):
    frequency: str
    periods_per_year: float
    shrinkage: float


class Covariance(TypedDict):
    assets: list[str]
    matrix: list[list[float]]


class CovarianceEstimate(Covariance):
    frequency: str
    periods_per_year: float
    shrinkage: float
    n_samples: int
    start: str
    end: str
    is_psd: bool
    min_eigenvalue: float
    condition_number: float | None


class RiskContributions(TypedDict):
    volatility: float
    contributions: dict[str, float]
    shares: dict[str, float | None]


def _check_assets(assets: Sequence[str]) -> None:
    if not assets or any(not isinstance(a, str) or not a for a in assets) or len(set(assets)) != len(assets):
        raise ValueError("asset IDs must be nonempty and unique")


def _spectrum(matrix: np.ndarray) -> tuple[float, float | None]:
    """Return the smallest eigenvalue and 2-norm condition number (None at numerical singularity)."""
    eigenvalues = np.linalg.eigvalsh(matrix)
    low, high = float(eigenvalues[0]), float(eigenvalues[-1])
    tolerance = matrix.shape[0] * np.finfo(float).eps * max(abs(low), abs(high))
    if low < -tolerance:
        raise ValueError("covariance must be positive semidefinite")
    return low, high / low if low > tolerance else None


def covariance_array(covariance: Covariance) -> np.ndarray:
    """Check a labeled annualized covariance matrix supplied to portfolio calculations."""
    assets = covariance["assets"]
    _check_assets(assets)
    matrix = np.asarray(covariance["matrix"], dtype=float)
    if matrix.shape != (len(assets), len(assets)) or not np.isfinite(matrix).all():
        raise ValueError("covariance must be a finite square matrix matching asset IDs")
    if not np.allclose(matrix, matrix.T, rtol=8 * np.finfo(float).eps, atol=0):
        raise ValueError("covariance must be symmetric")
    # Even a factor covariance B @ D @ B.T can differ by an ulp across the diagonal.
    if not np.array_equal(matrix, matrix.T):
        matrix = matrix / 2 + matrix.T / 2
    _spectrum(matrix)
    return matrix


def aligned_vector(values: Mapping[str, float], assets: Sequence[str]) -> np.ndarray:
    """Read exposures (or budgets) in covariance order, including explicitly zero entries."""
    if values.keys() != set(assets):
        raise ValueError("asset IDs must match covariance exactly")
    vector = np.asarray([values[a] for a in assets], dtype=float)
    if vector.shape != (len(assets),) or not np.isfinite(vector).all():
        raise ValueError("each asset must have one finite value")
    return vector


def estimate_covariance(panel: ReturnPanel, policy: CovariancePolicy) -> CovarianceEstimate:
    """Annualize the unbiased sample covariance with explicit shrinkage toward its diagonal.

    All assets must have returns for the same intervals. The caller supplies the
    native frequency and its annualization factor (e.g. weekly and 52).
    """
    assets, intervals = panel["assets"], panel["intervals"]
    _check_assets(assets)
    if len(intervals) < 2:
        raise ValueError("sample covariance requires at least two complete intervals")
    rows = np.asarray(panel["returns"], dtype=float)
    if rows.shape != (len(intervals), len(assets)) or not np.isfinite(rows).all():
        raise ValueError("return panel must contain one finite return per interval and asset")
    frequency, periods, shrinkage = policy["frequency"], policy["periods_per_year"], policy["shrinkage"]
    if frequency not in {"daily", "weekly"} or not math.isfinite(periods) or periods <= 0 or not 0 <= shrinkage <= 1:
        raise ValueError("specify daily/weekly frequency, positive periods_per_year, and shrinkage in [0, 1]")
    span = timedelta(days=1 if frequency == "daily" else 7)
    last_end = None
    for start, end in intervals:
        left, right = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if left.tzinfo is None or right.tzinfo is None:
            raise ValueError("return intervals require timezone-aware instants")
        if right - left != span or (last_end is not None and left < last_end):
            raise ValueError("return intervals must be ordered, nonoverlapping and match the sampled duration")
        last_end = right
    with np.errstate(over="raise", invalid="raise"):
        centered = rows - rows[0]  # Center on an observation first so a constant column has exactly zero risk.
        centered -= centered.mean(axis=0)
        sample = (centered.T @ centered) * (periods / (len(rows) - 1))
        matrix = (1 - shrinkage) * sample + shrinkage * np.diag(np.diag(sample))
    low, condition = _spectrum(matrix)
    return {
        "assets": list(assets), "matrix": matrix.tolist(), "frequency": frequency,
        "periods_per_year": periods, "shrinkage": shrinkage, "n_samples": len(rows),
        "start": intervals[0][0], "end": intervals[-1][1], "is_psd": True,
        "min_eigenvalue": low, "condition_number": condition,
    }


def risk_contributions(weights: Mapping[str, float], covariance: Covariance) -> RiskContributions:
    """Return annualized volatility, signed Euler contributions and their shares.

    Weights are fractions of total NAV. Base-currency cash may be implicit.
    Shares are undefined for a zero-volatility portfolio.
    """
    assets = covariance["assets"]
    matrix = covariance_array(covariance)
    vector = aligned_vector(weights, assets)
    with np.errstate(over="raise", invalid="raise"):
        terms = vector * (matrix @ vector)
    volatility = math.sqrt(max(0.0, math.fsum(terms)))
    contributions = {a: float(term) / volatility if volatility else 0.0 for a, term in zip(assets, terms)}
    return {
        "volatility": volatility,
        "contributions": contributions,
        "shares": {a: rc / volatility if volatility else None for a, rc in contributions.items()},
    }


__all__ = [
    "ReturnPanel", "CovariancePolicy", "Covariance", "CovarianceEstimate", "RiskContributions",
    "estimate_covariance", "risk_contributions", "covariance_array", "aligned_vector",
]
