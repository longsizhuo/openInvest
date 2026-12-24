"""Describe unusually large falls and rises against prior returns."""
from __future__ import annotations

import math
import numpy as np


def return_risk_observations(prior_closes, current_price, *, tail_probability=.05,
                             minimum_samples=60, lookback=252, horizons=(1, 5), prior_segments=None) -> dict:
    """Caller supplies only completed sessions before the current session.

    The quantile is an alert-sensitivity policy; the price-change threshold adapts
    to the asset's past distribution. Neither a tail rank nor an alert predicts
    a further decline or authorizes a trade.

    With disjoint past segments, only the supplied current tail is contiguous
    with the current price. Earlier segments contribute within-segment returns
    to the baseline, in chronological order.
    """
    if not 0 < tail_probability < .5 or minimum_samples < 2 or lookback < minimum_samples:
        raise ValueError("invalid observation policy")
    prices = [float(x) for x in prior_closes]
    segments = [[float(value) for value in segment] for segment in prior_segments or ()] + [prices]
    if (not math.isfinite(current_price) or current_price <= 0
            or any(not math.isfinite(x) or x <= 0 for segment in segments for x in segment)):
        return {"status": "invalid_price_history", "observations": []}
    observations = []
    for horizon in horizons:
        if horizon < 1 or (prior_segments is None and len(prices) < horizon):
            observations.append({"horizon_sessions": horizon, "status": "insufficient_history"})
            continue
        baseline = [segment[i] / segment[i-horizon] - 1 for segment in segments
                    for i in range(horizon, len(segment))][-lookback:]
        if len(prices) < horizon:
            observations.append({"horizon_sessions": horizon, "status": "insufficient_history", "sample_count": len(baseline),
                                 "reason": "current_comparison_requires_contiguous_sessions"})
            continue
        if len(baseline) < minimum_samples:
            observations.append({"horizon_sessions": horizon, "status": "insufficient_history", "sample_count": len(baseline)})
            continue
        change = current_price / prices[-horizon] - 1
        lower, upper = np.quantile(baseline, [tail_probability, 1 - tail_probability]).tolist()
        rank = sum(value <= change for value in baseline) / len(baseline)
        observations.append({"horizon_sessions": horizon, "status": "observed", "return_pct": change*100,
                             "reference_price": prices[-horizon], "threshold_pct": lower*100,
                             "historical_tail_rank": rank, "sample_count": len(baseline),
                             "breached": change < 0 and change <= lower,
                             # Keep the established downside fields used by risk assessment.
                             "upside": {"threshold_pct": upper*100,
                                        "historical_tail_rank": sum(value >= change for value in baseline) / len(baseline),
                                        "breached": change > 0 and change >= upper},
                             "forecast_probability": None, "execution_authorized": False})
    return {"status": "ok" if any(x["status"] == "observed" for x in observations) else "insufficient_history",
            "observations": observations}
