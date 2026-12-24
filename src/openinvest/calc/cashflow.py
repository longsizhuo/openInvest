"""Single-product, same-endpoint comparisons of a traded tranche with holding it."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class Posting:
    """Paired prices in one product's native currency/unit, at its observed sampling granularity."""

    product: str
    clock_basis: str
    at: date | datetime
    bid: Decimal
    ask: Decimal

    def __post_init__(self):
        if not self.product or not self.clock_basis:
            raise ValueError("a product and comparison clock are required")
        if isinstance(self.at, datetime):
            if self.at.utcoffset() is None:
                raise ValueError("an aware posting time is required")
            object.__setattr__(self, "at", self.at.astimezone(timezone.utc))
        elif not isinstance(self.at, date):
            raise ValueError("a completed-session date or aware posting time is required")
        if not (self.bid.is_finite() and self.ask.is_finite() and 0 < self.bid <= self.ask):
            raise ValueError("posting requires positive noncrossed prices")

    @property
    def midpoint(self):
        return (self.bid + self.ask) / 2


@dataclass(frozen=True)
class CashflowLeg:
    """A fill or incremental terminal valuation, with its total off-quote charge."""

    role: Literal["buy", "sell", "added_terminal_bid", "foregone_terminal_bid"]
    posting: Posting
    quantity: Decimal
    extra_fee: Decimal | None

    def __post_init__(self):
        if not self.quantity.is_finite() or self.quantity <= 0:
            raise ValueError("leg quantity must be finite and positive")
        if self.extra_fee is not None and (not self.extra_fee.is_finite() or self.extra_fee < 0):
            raise ValueError("off-quote fees must be finite and nonnegative")

    @property
    def quote_side(self):
        return "ask" if self.role == "buy" else "bid"

    @property
    def price(self):
        return self.posting.ask if self.quote_side == "ask" else self.posting.bid

    @property
    def quoted_cash(self):
        cash = self.price * self.quantity
        return -cash if self.role in ("buy", "foregone_terminal_bid") else cash

    @property
    def cash_after_known_fees(self):
        if self.extra_fee is None:
            return self.quoted_cash
        if self.role == "foregone_terminal_bid":
            # Selling now also forgoes the charge on selling this tranche at the endpoint.
            return self.quoted_cash + self.extra_fee
        return self.quoted_cash - self.extra_fee


@dataclass(frozen=True)
class CashflowComparison:
    origin: Posting
    terminal: Posting
    opening_quantity: Decimal
    remaining_quantity: Decimal
    tranche_quantity: Decimal
    legs: tuple[CashflowLeg, ...]
    terminal_fee_per_unit: Decimal | None
    opening_book_cost_per_unit: Decimal | None

    @property
    def net_terminal_proceeds(self):
        """Actual fill cash plus liquidation of the remaining units at the terminal bid."""
        fills = [leg for leg in self.legs if leg.role in ("buy", "sell")]
        if any(leg.extra_fee is None for leg in fills):
            return None
        proceeds = sum((leg.cash_after_known_fees for leg in fills), start=Decimal(0))
        if self.remaining_quantity:
            if self.terminal_fee_per_unit is None:
                return None
            proceeds += self.remaining_quantity * (self.terminal.bid - self.terminal_fee_per_unit)
        return proceeds

    @property
    def quoted_difference(self):
        return sum((leg.quoted_cash for leg in self.legs), start=Decimal(0))

    @property
    def difference_after_known_fees(self):
        return sum((leg.cash_after_known_fees for leg in self.legs), start=Decimal(0))

    @property
    def net_difference(self):
        if any(leg.extra_fee is None for leg in self.legs):
            return None
        return self.difference_after_known_fees

    @property
    def origin_midpoint_pct(self):
        """Difference after known charges per origin-midpoint notional of the compared tranche."""
        return 100 * self.difference_after_known_fees / (self.tranche_quantity * self.origin.midpoint)

    @property
    def opening_book_cost(self):
        if not self.opening_quantity:
            return Decimal(0)
        if self.opening_book_cost_per_unit is not None:
            return self.opening_quantity * self.opening_book_cost_per_unit
        return None

    @property
    def net_pnl_vs_opening_book_cost(self):
        proceeds, basis = self.net_terminal_proceeds, self.opening_book_cost
        return proceeds - basis if proceeds is not None and basis is not None else None

    def explanation(self):
        """JSON-ready leg amounts and their common endpoint, exactly as used in the totals."""
        proceeds = self.net_terminal_proceeds
        opening_bid_value = self.opening_quantity * self.origin.bid

        def amount(value):
            return None if value is None else str(value)

        return {
            "product": self.origin.product,
            "origin_clock_basis": self.origin.clock_basis,
            "terminal_clock_basis": self.terminal.clock_basis,
            "quoted_sides_include_spread": True,
            "origin": self.origin.at.isoformat(),
            "terminal": self.terminal.at.isoformat(),
            "opening_quantity": str(self.opening_quantity),
            "remaining_quantity": str(self.remaining_quantity),
            "opening_bid_value_before_fees": str(opening_bid_value),
            "opening_book_cost": amount(self.opening_book_cost),
            "remaining_terminal_bid_value_before_fees": str(self.remaining_quantity * self.terminal.bid),
            "terminal_fee_per_unit": amount(self.terminal_fee_per_unit),
            "net_terminal_proceeds": amount(proceeds),
            "net_change_from_opening_bid_before_fees": str(proceeds - opening_bid_value) if proceeds is not None else None,
            "net_pnl_vs_opening_book_cost": amount(self.net_pnl_vs_opening_book_cost),
            "tranche_quantity": str(self.tranche_quantity),
            "reduced_quantity_at_terminal": str(max(Decimal(0), self.opening_quantity - self.remaining_quantity)),
            "origin_midpoint_notional": str(self.tranche_quantity * self.origin.midpoint),
            "legs": [
                {"role": leg.role, "at": leg.posting.at.isoformat(), "clock_basis": leg.posting.clock_basis,
                 "quote_side": leg.quote_side,
                 "unit_price": str(leg.price), "quantity": str(leg.quantity), "quoted_cash": str(leg.quoted_cash),
                 "extra_fee": amount(leg.extra_fee),
                 "cash_after_known_fees": str(leg.cash_after_known_fees)}
                for leg in self.legs
            ],
            "quoted_difference": str(self.quoted_difference),
            "difference_after_known_fees": str(self.difference_after_known_fees),
            "difference_after_known_fees_pct_of_origin_midpoint": str(self.origin_midpoint_pct),
            "net_difference": amount(self.net_difference),
        }


def compare_to_hold(origin: Posting, terminal: Posting, *, opening_quantity: Decimal, tranche_quantity: Decimal,
                    trades: tuple[CashflowLeg, ...], terminal_fee_per_unit: Decimal | None,
                    entry_clock_basis: str | None = None, terminal_clock_basis: str | None = None,
                    opening_book_cost_per_unit: Decimal | None = None) -> CashflowComparison:
    """Compare fills of the registered tranche with leaving the opening position alone.

    Quantities belong to the fills. The registered tranche is the common
    normalization quantity even when only part is filled or bought back.

    Mark both residual holdings at the same terminal bid, including the supplied
    per-unit exit charge. Their common units cancel. An empty trade list leaves
    the original exposure and a zero difference, including when fees are unknown.
    The origin midpoint is solely a scale, never a fill price or book cost.
    Each role uses the origin clock unless another sampling rule was registered.
    A supplied opening book cost includes acquisition charges and uses the
    same native price unit. Proceeds include fill and terminal liquidation
    charges. The opening bid comparator is a mark before liquidation charges.
    """
    if not (opening_quantity.is_finite() and opening_quantity >= 0
            and tranche_quantity.is_finite() and tranche_quantity > 0):
        raise ValueError("invalid opening or tranche quantity")
    for label, amount in (("opening book cost", opening_book_cost_per_unit), ("terminal fee", terminal_fee_per_unit)):
        if amount is not None and (not amount.is_finite() or amount < 0):
            raise ValueError(f"{label} per unit must be finite and nonnegative")
    previous = origin
    remaining = opening_quantity
    legs = list(trades)

    def check_posting(posting, expected_clock):
        if posting.product != origin.product or posting.clock_basis != expected_clock:
            raise ValueError("cashflow posting differs from the registered product or clock")
        if type(posting.at) is not type(origin.at) or posting.at < previous.at:
            raise ValueError("cashflow postings require ordered times of the same granularity")
        if posting.at == previous.at and (posting.bid, posting.ask) != (previous.bid, previous.ask):
            raise ValueError("conflicting prices for the same posting")

    trade_clock = origin.clock_basis if entry_clock_basis is None else entry_clock_basis
    for trade in trades:
        check_posting(trade.posting, trade_clock)
        previous = trade.posting
        if trade.role not in ("buy", "sell"):
            raise ValueError("trade side must be buy or sell")
        remaining += trade.quantity if trade.role == "buy" else -trade.quantity
        if remaining < 0:
            raise ValueError("sale exceeds the remaining holding")
        if abs(remaining - opening_quantity) > tranche_quantity:
            raise ValueError("changed exposure exceeds the registered tranche")
    check_posting(terminal, origin.clock_basis if terminal_clock_basis is None else terminal_clock_basis)
    changed = remaining - opening_quantity
    if changed:
        role = "added_terminal_bid" if changed > 0 else "foregone_terminal_bid"
        fee = abs(changed) * terminal_fee_per_unit if terminal_fee_per_unit is not None else None
        legs.append(CashflowLeg(role, terminal, abs(changed), fee))
    return CashflowComparison(origin, terminal, opening_quantity, remaining, tranche_quantity, tuple(legs),
                              terminal_fee_per_unit, opening_book_cost_per_unit)
