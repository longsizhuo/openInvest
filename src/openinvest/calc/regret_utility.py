"""Choose decision-time horizons and score fixed ADD/HOLD/TRIM counterfactuals."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from itertools import groupby, pairwise
from math import ceil
from statistics import median, stdev
from typing import Literal

from openinvest.calc.cashflow import CashflowLeg, Posting, compare_to_hold

Action = Literal["ADD", "HOLD", "TRIM"]
ACTIONS: tuple[Action, ...] = ("ADD", "HOLD", "TRIM")
SessionTime = date | datetime

# Estimate local volatility from roughly one quarter of sessions. Require at
# least one month of returns and bound the break-even window to a trading month.
VOLATILITY_LOOKBACK = 63
MIN_VOLATILITY_RETURNS = 21
MAX_SHORT_SESSIONS = 21
MIN_REGIME_RUNS = 3


class HorizonUnavailable(ValueError):
    """Available observations cannot establish the requested endogenous horizon."""


@dataclass(frozen=True)
class HorizonPair:
    h_short: int
    h_long: int

    def __post_init__(self):
        if type(self.h_short) is not int or type(self.h_long) is not int or not 1 <= self.h_short < self.h_long:
            raise ValueError("horizons must be integer sessions with 1 <= H_short < H_long")

    def __str__(self):
        return f"D{self.h_short}/D{self.h_long}"


@dataclass(frozen=True)
class HorizonSession:
    """One completed session of the same product, dated by when it was knowable.

    Keep a missing session on the calendar with no midpoint or regime. A
    regime label describes the state knowable at that session's close.
    """

    available_at: SessionTime
    midpoint: Decimal | None
    regime: str | None


@dataclass(frozen=True)
class FrictionHorizon:
    h_short: int
    as_of: SessionTime
    quote_at: SessionTime
    spread_rate: Decimal
    buy_fee_rate: Decimal
    sell_fee_rate: Decimal
    round_trip_friction_rate: Decimal
    break_even_return: Decimal
    session_volatility: Decimal
    volatility_samples: int
    volatility_lookback: int
    min_volatility_samples: int
    max_short_sessions: int


@dataclass(frozen=True)
class StrategicHorizon:
    h_long: int
    regime_at: SessionTime
    regime: str
    completed_regime_runs: int
    median_regime_sessions: Decimal
    min_regime_runs: int


@dataclass(frozen=True)
class RegretScore:
    """All amounts are percentage points of the same origin-midpoint tranche notional."""

    loss_short: Decimal        # Maximum peak-to-trough loss of the entire exposed position
    miss_long: Decimal         # Best feasible net P&L less this action's net P&L
    avoided_short: Decimal     # Positive short-endpoint excess over HOLD from trimming
    opportunity_long: Decimal  # Positive long-endpoint excess over HOLD from adding
    excess_short: Decimal      # Signed short-endpoint excess over HOLD
    excess_long: Decimal       # Signed long-endpoint excess over HOLD
    utility: Decimal


@contextmanager
def regret_precision() -> Iterator[Context]:
    """Use a private 28-digit financial calculation context for scores and their inputs."""
    with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                              capitals=1, clamp=0, flags=[], traps=[InvalidOperation, DivisionByZero, Overflow])) as ctx:
        yield ctx


def _as_of_sessions(history: Sequence[HorizonSession], as_of: SessionTime) -> list[HorizonSession]:
    if isinstance(as_of, datetime) and as_of.utcoffset() is None:
        raise ValueError("an aware as_of is required for timestamped sessions")
    sessions = [session for session in history if session.available_at <= as_of]
    if any(left.available_at >= right.available_at for left, right in pairwise(sessions)):
        raise ValueError("historical sessions must be strictly ordered")
    return sessions


@regret_precision()
def derive_friction_horizon(
    history: Sequence[HorizonSession],
    *,
    as_of: SessionTime,
    quote: Posting,
    buy_fee_rate: Decimal,
    sell_fee_rate: Decimal,
    lookback: int = VOLATILITY_LOOKBACK,
    min_samples: int = MIN_VOLATILITY_RETURNS,
    max_sessions: int = MAX_SHORT_SESSIONS,
) -> FrictionHorizon:
    """Find the first h >= 1 whose sigma * sqrt(h) covers current round-trip costs.

    Sigma is the sample standard deviation of adjacent one-session midpoint
    returns. The diffusion scale assumes approximately uncorrelated shocks.
    Break-even is the price move needed for fee-net bid proceeds to equal the
    fee-inclusive ask, holding proportional spread and fee rates constant.
    The quote and rates must have been available at the decision cutoff.
    """
    if not 2 <= min_samples <= lookback or max_sessions < 1:
        raise ValueError("invalid volatility sample requirements or short-horizon bound")
    past = _as_of_sessions(history, as_of)
    if quote.at > as_of:
        raise ValueError("friction quote was unavailable as of the decision cutoff")
    if any(rate is None or not rate.is_finite() or not 0 <= rate < 1 for rate in (buy_fee_rate, sell_fee_rate)):
        raise ValueError("known finite buy and sell fee rates in [0, 1) are required")
    prices = [row.midpoint for row in past[-(lookback + 1):]]
    if any(p is not None and (not p.is_finite() or p <= 0) for p in prices):
        raise ValueError("historical midpoints must be positive and finite")
    returns = [right / left - 1 for left, right in pairwise(prices) if left is not None and right is not None]
    if len(returns) < min_samples:
        raise HorizonUnavailable(f"volatility requires {min_samples} adjacent returns as of cutoff; got {len(returns)}")

    volatility = stdev(returns)
    proceeds = quote.bid * (1 - sell_fee_rate)
    friction = quote.ask * (1 + buy_fee_rate) - proceeds
    break_even = friction / proceeds
    if break_even and not volatility:
        raise HorizonUnavailable("positive round-trip friction with zero historical volatility")
    h_short = max(1, ceil((break_even / volatility) ** 2)) if break_even else 1
    if h_short > max_sessions:
        raise HorizonUnavailable(f"friction break-even needs {h_short} sessions; maximum is {max_sessions}")
    return FrictionHorizon(h_short, as_of, quote.at, (quote.ask - quote.bid) / quote.midpoint,
                           buy_fee_rate, sell_fee_rate, friction / quote.midpoint, break_even,
                           volatility, len(returns), lookback, min_samples, max_sessions)


@regret_precision()
def derive_strategic_horizon(
    history: Sequence[HorizonSession],
    *,
    as_of: SessionTime,
    h_short: int,
    min_runs: int = MIN_REGIME_RUNS,
) -> StrategicHorizon:
    """Round up the median completed duration of the current regime in sessions.

    Count a run only when its start and end are bounded by observed changes.
    The first run, the current run and runs bordering an unknown are censored.
    Use at least h_short + 1 to keep the strategic endpoint strictly later.
    """
    if type(h_short) is not int or h_short < 1 or min_runs < 1:
        raise ValueError("positive short horizon and minimum run count required")
    past = _as_of_sessions(history, as_of)
    unknown = (None, "unknown")
    if not past or past[-1].regime in unknown:
        raise HorizonUnavailable("current regime unavailable as of cutoff")
    regime = past[-1].regime
    runs = [(state, sum(1 for _ in group)) for state, group in groupby(row.regime for row in past)]
    durations = [Decimal(n) for (left, _), (state, n), (right, _) in zip(runs, runs[1:], runs[2:])
                 if state == regime and left not in unknown and right not in unknown]
    if len(durations) < min_runs:
        raise HorizonUnavailable(f"regime {regime} requires {min_runs} completed runs as of cutoff; got {len(durations)}")
    middle = median(durations)
    return StrategicHorizon(max(h_short + 1, ceil(middle)), past[-1].available_at,
                            regime, len(durations), middle, min_runs)


def tranche_pct(amount: Decimal, origin_notional: Decimal) -> Decimal:
    """Percentage points of the common fixed decision tranche."""
    if not origin_notional.is_finite() or origin_notional <= 0:
        raise ValueError("positive finite origin notional required")
    return 100 * amount / origin_notional


@regret_precision()
def score_regret(
    origin: Posting,
    short_marks: Sequence[Posting],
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
    """Score one decision along a nonempty short path and at a later endpoint.

    The caller supplies D1..H_short and H_long on the registered observation clock. ADD
    buys one tranche at the origin ask, TRIM sells one tranche at the bid, and
    HOLD keeps the opening quantity. Every action uses the same terminal bid.
    Fees are off-quote charges in native currency per unit. Supply known fees
    for net scores or explicit cost assumptions for a labeled scenario.

    The short loss is the largest decline in net liquidation wealth, starting
    immediately before execution and including the post-fill mark and all short
    session marks. A common cash balance cancels. The drawdown denominator is
    the fixed tranche notional, so that all four terms are additive. At H_long the
    common HOLD wealth also cancels from best-minus-chosen counterfactual P&L.
    """
    if not short_marks or len(short_marks) != len(short_exit_fees):
        raise ValueError("a nonempty short path with one exit fee per session mark is required")
    if ("HOLD" not in feasible_actions or len(set(feasible_actions)) != len(feasible_actions)
            or not set(feasible_actions).issubset(ACTIONS)):
        raise ValueError("feasible actions must be distinct ADD/HOLD/TRIM actions including HOLD")
    if any(not weight.is_finite() or weight < 0 for weight in (lambda_loss, lambda_miss)):
        raise ValueError("risk weights must be finite and nonnegative")
    fees = (buy_fee_per_unit, sell_fee_per_unit, *short_exit_fees, terminal_fee_per_unit)
    if any(fee is None or not fee.is_finite() or fee < 0 for fee in fees):
        raise ValueError("off-quote fees must be known, finite and nonnegative")

    clock = short_marks[0].clock_basis
    previous = origin
    for posting in (*short_marks, terminal):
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
             *((mark, fee, clock) for mark, fee in zip(short_marks, short_exit_fees))]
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
        excess_short = tranche_pct(comparison.net_difference, notional)
        avoided = max(Decimal(0), excess_short) if action == "TRIM" else Decimal(0)
        excess_long = tranche_pct(excess[action], notional)
        opportunity = max(Decimal(0), excess_long) if action == "ADD" else Decimal(0)
        scores[action] = RegretScore(loss, miss, avoided, opportunity, excess_short, excess_long,
                                     avoided + opportunity - lambda_loss * loss - lambda_miss * miss)
    return scores
