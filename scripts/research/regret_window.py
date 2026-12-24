"""Local replay window on the archive's registered session calendar."""

from dataclasses import dataclass
from decimal import Decimal

from openinvest.calc.cashflow import Posting
from openinvest.calc.regime_probability import compute_regime_return_frame
from openinvest.calc.regret_utility import Action, HorizonPair, HorizonSession, RegretScore, regret_precision
from openinvest.calc.user_alpha import HorizonInputs, TrajectoryRegret, score_trajectory


@regret_precision()
def session_history(symbol, calendar, marks, thresholds):
    """Build trailing-only regime labels on qualified closes and keep calendar gaps."""
    import pandas as pd

    closes = {day: mark.midpoint for day, mark in zip(calendar, marks, strict=True) if mark is not None}
    frame = pd.DataFrame({"Close": [float(mid) for mid in closes.values()]}, index=pd.to_datetime(list(closes)))
    classified = compute_regime_return_frame(frame, symbol, windows=(), regime_thresholds=thresholds)
    regimes = dict(zip(closes, classified["regime"], strict=True)) if closes else {}
    return tuple(HorizonSession(day, closes.get(day), regimes.get(day)) for day in calendar)


@dataclass(frozen=True)
class ResearchWindow:
    origin: Posting | None
    future: tuple[Posting | None, ...]  # index 0 is D1, including unavailable sessions
    opening_quantity: Decimal
    tranche_quantity: Decimal
    cost_basis: str
    unavailable: str = ""
    modeled_side_rate: Decimal | None = None
    horizon_inputs: HorizonInputs | None = None


LEGACY_CONTROL = HorizonPair(5, 20)
CIO_ACTION = {"BUY": "ADD", "ACCUMULATE": "ADD", "ADD": "ADD", "HOLD": "HOLD", "TRIM": "TRIM", "SELL": "TRIM"}


def score_window(window: ResearchWindow, horizons: HorizonPair | None, lambda_loss=Decimal(1), lambda_miss=Decimal(1)
                 ) -> TrajectoryRegret:
    # Bank quotes encode the spread on their own. An explicit spread-only scenario
    # uses zero extra charges, while the archived actual charge remains unknown.
    rate = Decimal(0) if window.cost_basis == "quoted_spread_only" else window.modeled_side_rate
    if rate is None:
        raise ValueError("modeled cost scenario requires its registered side rate")
    return score_trajectory(
        window.origin, window.future, opening_quantity=window.opening_quantity,
        tranche_quantity=window.tranche_quantity, buy_fee_rate=rate, sell_fee_rate=rate,
        horizons=horizons, horizon_inputs=window.horizon_inputs, lambda_loss=lambda_loss, lambda_miss=lambda_miss,
    )


def window_policy(horizons: HorizonPair | None) -> str:
    return "endogenous" if horizons is None else str(horizons)


@dataclass(frozen=True)
class Evidence:
    state: str
    net_calendar_day_medians_pct: dict[str, Decimal]
    price_percentile: Decimal
    price_vs_ma20: str
    price_vs_ma120: str
    defense_triggered: bool


@dataclass(frozen=True)
class CalibrationCase:
    case_id: str
    evidence: Evidence
    policy: str
    horizons: HorizonPair
    old: Action
    scores: dict[Action, RegretScore]


def classify_evidence(edges, spot, ma20, ma120, quantile, low, defense, *, reliable=True):
    """Classify the contemporaneous evidence used by each candidate instruction."""
    state = "unconfirmed"
    if defense or (reliable and max(edges.values()) <= 0 and spot < ma120 and ma20 < ma120):
        state = "downside"
    elif reliable and min(edges.values()) > 0 and spot >= ma120 and (spot < ma20 or quantile <= low):
        state = "supported_pullback"
    return Evidence(state, edges, quantile, "below" if spot < ma20 else "at_or_above",
                    "below" if spot < ma120 else "at_or_above", defense)
