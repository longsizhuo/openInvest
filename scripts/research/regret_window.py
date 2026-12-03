"""Local replay window on the archive's registered session calendar."""

from dataclasses import dataclass
from decimal import Decimal

from openinvest.calc.cashflow import Posting


@dataclass(frozen=True)
class ResearchWindow:
    origin: Posting | None
    future: tuple[Posting | None, ...]  # index 0 is D1, including unavailable sessions
    opening_quantity: Decimal
    tranche_quantity: Decimal
    cost_basis: str
    unavailable: str = ""
    modeled_side_rate: Decimal | None = None
