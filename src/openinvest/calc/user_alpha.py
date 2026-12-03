"""Compare one frozen recommendation, attributed fills and unchanged exposure in native currency."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json

from openinvest.calc.cashflow import CashflowComparison, CashflowLeg, Posting
from openinvest.calc.regret_utility import regret_precision, tranche_pct

EVIDENCE = ("broker_confirmed", "self_reported", "paper", "unknown", "ambiguous")


def make_plan_receipt(*, decision_id, context_id, symbol, action, opening_units, units, price,
                      fee, currency, valuation_at, presented_at, instrument_type, price_basis,
                      buy_fee_rate, sell_fee_rate, bundle_ref=None):
    """The reference changes with the priced plan, independently of request timing."""
    receipt = dict(decision_id=decision_id, context_id=context_id, symbol=symbol, action=action,
                   opening_units=opening_units, units=units, price=price, fee=fee, currency=currency,
                   valuation_at=valuation_at, instrument_type=instrument_type, price_basis=price_basis,
                   buy_fee_rate=buy_fee_rate, sell_fee_rate=sell_fee_rate, bundle_ref=bundle_ref)
    canonical = json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return {**receipt, "plan_ref": hashlib.sha256(canonical.encode()).hexdigest(), "presented_at": presented_at}


def _amount(value):
    return Decimal(str(value))


@regret_precision()
def net_results(plan, first_close, terminal_price, *, first_at, terminal_at, fills):
    """Value cash and opening units at a common exit; each fill supplies its total actual fee.

    Plan/terminal prices are scenario marks. No actual liquidation is asserted.
    Use the same absolute comparison notional for both sides, including a partial fill.
    """
    opened = _amount(plan["opening_units"])
    qty = _amount(plan["units"])
    limit = _amount(plan["price"])
    price = _amount(first_close)
    end_price = _amount(terminal_price)
    symbol = plan["symbol"]
    origin = Posting(symbol, "first_post_registration_close", first_at, price, price)
    terminal = Posting(symbol, "completed_session_close", terminal_at, end_price, end_price)
    exit_rate = plan["sell_fee_rate"]
    exit_fee = end_price * _amount(exit_rate) if exit_rate is not None else None
    plan_trades = ()
    if plan["action"] != "HOLD":
        side = plan["action"].lower()
        within_limit = price <= limit if side == "buy" else price >= limit
        rate = plan[side + "_fee_rate"]
        plan_trades = ((CashflowLeg(side, origin, qty, qty * price * _amount(rate)),)
                       if within_limit and rate is not None else None)
    scale = qty if qty else opened

    def terminal_pnl(trades):
        if trades is None:
            return None
        remaining = opened + sum(leg.quantity if leg.role == "buy" else -leg.quantity for leg in trades)
        if remaining < 0:
            raise ValueError("sale exceeds opening exposure")
        cashflow = CashflowComparison(origin, terminal, opened, remaining, scale, trades, exit_fee, None)
        proceeds = cashflow.net_terminal_proceeds
        return proceeds - opened * price if proceeds is not None else None

    system, hold, user = (terminal_pnl(legs) for legs in (plan_trades, (), fills))
    amounts = {"system_net": system, "hold_net": hold, "user_net": user,
               "user_minus_system": user - system if user is not None and system is not None else None,
               "user_minus_hold": user - hold if user is not None and hold is not None else None,
               "reference_notional": scale * limit}
    return {k: float(v) if v is not None else None for k, v in amounts.items()}


def fill_legs(trades, plan, bound, terminal_at, close_day, zone):
    """Keep only attributable native fills within the comparison window."""
    legs = []
    for trade in trades:
        stamp = trade.get("ts")
        day = trade.get("trade_date")
        at = datetime.fromisoformat(stamp) if stamp and "T" in stamp else None
        if at is None or at.utcoffset() is None:
            if not day or not bound.astimezone(zone).date().isoformat() < day < close_day:
                return None, "成交时间精度不足，无法确认成交属于此窗口"
            at = date.fromisoformat(day)
        elif not bound < at or (at > terminal_at if isinstance(terminal_at, datetime)
                                else at.astimezone(zone).date().isoformat() >= close_day):
            return None, "成交不在已登记方案与期末估值之间"
        fee = trade.get("fee")
        if (trade.get("fee_status") not in ("reported", "reported_zero") or fee is None
                or (fee != 0 and trade.get("fee_currency") != plan["currency"])):
            return None, "缺少同币种的实际成交费用"
        if trade.get("fill_currency") != plan["currency"] or trade.get("price") is None or not trade.get("units"):
            return None, "缺少同币种的成交价或数量"
        px = _amount(trade["price"])
        legs.append(CashflowLeg(trade["direction"].lower(), Posting(plan["symbol"], "reported_fill", at, px, px),
                                _amount(trade["units"]), _amount(fee)))
    inventory = _amount(plan["opening_units"])
    sessions = defaultdict(list)
    for leg in legs:
        at = leg.posting.at
        sessions[at.astimezone(zone).date() if isinstance(at, datetime) else at].append(leg)
    for day in sorted(sessions):
        fills = sessions[day]
        groups = defaultdict(list)
        timed = all(isinstance(leg.posting.at, datetime) for leg in fills)
        for leg in fills:
            groups[leg.posting.at if timed else day].append(leg)
        for stamp in sorted(groups):
            # Without finer timing, sales must be covered before simultaneous purchases.
            bids = groups[stamp]
            inventory -= sum(leg.quantity for leg in bids if leg.role == "sell")
            if inventory < 0:
                return None, "卖出数量超过当时可核实的持仓"
            inventory += sum(leg.quantity for leg in bids if leg.role == "buy")
    return tuple(legs), None


@regret_precision()
def evidence_cohorts(rows):
    result = {}
    for evidence in EVIDENCE:
        cohort = [r for r in rows if r["execution_evidence"] == evidence]
        paired = [r for r in cohort if r["user_minus_system"] is not None and r["user_minus_hold"] is not None and r["reference_notional"] > 0]
        def mean(field):
            if paired:
                return float(sum(tranche_pct(_amount(r[field]), _amount(r["reference_notional"])) for r in paired) / len(paired))
            return None
        result[evidence] = {"count": len(cohort), "paired_count": len(paired),
                            "mean_user_minus_system_pct": mean("user_minus_system"),
                            "mean_user_minus_hold_pct": mean("user_minus_hold")}
    return result
