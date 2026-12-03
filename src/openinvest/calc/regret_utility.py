"""Score a fixed ADD/HOLD/TRIM counterfactual at five sessions and a later endpoint."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from typing import Literal

from openinvest.calc.cashflow import CashflowLeg, Posting, compare_to_hold

Action = Literal["ADD", "HOLD", "TRIM"]
ACTIONS: tuple[Action, ...] = ("ADD", "HOLD", "TRIM")


@dataclass(frozen=True)
class RegretScore:
    """All amounts are percentage points of the same origin-midpoint tranche notional."""

    loss_5d: Decimal         # Maximum peak-to-trough loss of the entire exposed position
    miss_xd: Decimal         # Best feasible net P&L less this action's net P&L
    avoided_5d: Decimal      # Positive D5 net excess over HOLD from trimming
    opportunity_xd: Decimal  # Positive DX net excess over HOLD from adding
    excess_5d: Decimal       # Signed D5 net excess over HOLD
    excess_xd: Decimal       # Signed DX net excess over HOLD
    utility: Decimal


@contextmanager
def regret_precision() -> Iterator[Context]:
    """Use a private 28-digit financial calculation context for scores and their inputs."""
    with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                              capitals=1, clamp=0, flags=[], traps=[InvalidOperation, DivisionByZero, Overflow])) as ctx:
        yield ctx


def tranche_pct(amount: Decimal, origin_notional: Decimal) -> Decimal:
    """Percentage points of the common fixed decision tranche."""
    if not origin_notional.is_finite() or origin_notional <= 0:
        raise ValueError("positive finite origin notional required")
    return 100 * amount / origin_notional


@regret_precision()
def score_regret(
    origin: Posting,
    first_five: Sequence[Posting],
    terminal: Posting,
    *,
    opening_quantity: Decimal,
    tranche_quantity: Decimal,
    buy_fee_per_unit: Decimal,
    sell_fee_per_unit: Decimal,
    short_exit_fees: Sequence[Decimal],
    terminal_fee_per_unit: Decimal,
    feasible_actions: Sequence[Action] = ACTIONS,
    lambda_loss: Decimal = Decimal(1),
    lambda_miss: Decimal = Decimal(1),
) -> dict[Action, RegretScore]:
    """Score one decision at a caller-selected X > 5 (e.g. 20 or 60 trading sessions).

    The caller selects D1..D5 and DX on the registered observation clock. ADD
    buys one tranche at the origin ask, TRIM sells one tranche at the bid, and
    HOLD keeps the opening quantity. Every action uses the same terminal bid.
    Fees are off-quote charges in native currency per unit. Supply known fees
    for net scores or explicit cost assumptions for a labeled scenario.

    The short loss is the largest decline in net liquidation wealth, starting
    immediately before execution and including the post-fill mark and all five
    session marks. A common cash balance cancels. The drawdown denominator is
    the fixed tranche notional, so that all four terms are additive. At DX the
    common HOLD wealth also cancels from best-minus-chosen counterfactual P&L.
    """
    if len(first_five) != 5 or len(short_exit_fees) != 5:
        raise ValueError("five session marks and five per-unit exit fees are required")
    if ("HOLD" not in feasible_actions or len(set(feasible_actions)) != len(feasible_actions)
            or not set(feasible_actions).issubset(ACTIONS)):
        raise ValueError("feasible actions must be distinct ADD/HOLD/TRIM actions including HOLD")
    if any(not weight.is_finite() or weight < 0 for weight in (lambda_loss, lambda_miss)):
        raise ValueError("risk weights must be finite and nonnegative")
    fees = (buy_fee_per_unit, sell_fee_per_unit, *short_exit_fees, terminal_fee_per_unit)
    if any(fee is None or not fee.is_finite() or fee < 0 for fee in fees):
        raise ValueError("off-quote fees must be known, finite and nonnegative")

    clock = first_five[0].clock_basis
    previous = origin
    for posting in (*first_five, terminal):
        if type(posting.at) is not type(origin.at) or posting.at <= previous.at:
            raise ValueError("session marks must strictly follow the origin in chronological order")
        previous = posting

    def compare(trades, mark, fee, terminal_clock):
        return compare_to_hold(
            origin, mark, opening_quantity=opening_quantity, tranche_quantity=tranche_quantity,
            trades=trades, terminal_fee_per_unit=fee, terminal_clock_basis=terminal_clock,
        )

    fills = {}
    for action in feasible_actions:
        if action == "HOLD":
            fills[action] = ()
        else:
            side, fee = ("buy", buy_fee_per_unit) if action == "ADD" else ("sell", sell_fee_per_unit)
            fills[action] = (CashflowLeg(side, origin, tranche_quantity, tranche_quantity * fee),)

    excess = {action: compare(trades, terminal, terminal_fee_per_unit, clock).net_difference
              for action, trades in fills.items()}
    best = max(excess.values())
    notional = origin.midpoint * tranche_quantity
    marks = [(origin, sell_fee_per_unit, origin.clock_basis),
             *((mark, fee, clock) for mark, fee in zip(first_five, short_exit_fees))]
    scores = {}
    for action, trades in fills.items():
        peak = opening_quantity * (origin.bid - sell_fee_per_unit)
        drawdown = Decimal(0)
        for mark, fee, terminal_clock in marks:
            comparison = compare(trades, mark, fee, terminal_clock)
            wealth = comparison.net_terminal_proceeds
            peak = max(peak, wealth)
            drawdown = max(drawdown, peak - wealth)

        loss = tranche_pct(drawdown, notional)
        miss = tranche_pct(best - excess[action], notional)
        excess_5d = tranche_pct(comparison.net_difference, notional)
        avoided = max(Decimal(0), excess_5d) if action == "TRIM" else Decimal(0)
        excess_xd = tranche_pct(excess[action], notional)
        opportunity = max(Decimal(0), excess_xd) if action == "ADD" else Decimal(0)
        scores[action] = RegretScore(loss, miss, avoided, opportunity, excess_5d, excess_xd,
                                     avoided + opportunity - lambda_loss * loss - lambda_miss * miss)
    return scores
