"""Local replay window on the archive's registered session calendar."""

from dataclasses import dataclass
from decimal import Decimal

from openinvest.calc.cashflow import Posting
from openinvest.calc.regret_utility import Action, RegretScore


@dataclass(frozen=True)
class ResearchWindow:
    origin: Posting | None
    future: tuple[Posting | None, ...]  # index 0 is D1, including unavailable sessions
    opening_quantity: Decimal
    tranche_quantity: Decimal
    cost_basis: str
    unavailable: str = ""
    modeled_side_rate: Decimal | None = None


HORIZONS = (20, 60)  # Terminal session offsets in C3. Evidence quantiles use calendar days.
CIO_ACTION = {"BUY": "ADD", "ACCUMULATE": "ADD", "ADD": "ADD", "HOLD": "HOLD", "TRIM": "TRIM", "SELL": "TRIM"}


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
    horizon: int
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
