"""Causal daily paper replay, with decision, acceptance and execution clocks.

    python -m scripts.backtest_runner --workspace /tmp/invest-study --init-only
    # Put documented timestamped inputs in that workspace, then run:
    python -m scripts.backtest_runner --workspace /tmp/invest-study --skip-warmup \
        --walk-forward --start 2026-01-05 --end 2026-01-07 --step 1 \
        --assets 510300.SS --decisions signals.jsonl --out result.json

Daily sessions use a UTC day-end information cutoff. This daily proxy never
fills from a signal bar, and does not claim execution at exactly two hours.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from openinvest.calc.decision_clock import ResponseClock
from scripts.backtest_market import DailyTape, DataUnavailable, cutoff, stamp

ENGINE = "daily-pit-v2"


def require_rankable(result):
    """Prevent a legacy or incomplete experiment from being ranked as a strict trial."""
    validation = result.get("validation") or {}
    if (
        validation.get("engine") != ENGINE
        or validation.get("mode") != "strict"
        or validation.get("price_vintage") != "observed_by_cutoff"
        or not validation.get("market_sha256")
        or result.get("coverage", {}).get("missing_decisions") != []
        or not result.get("coverage", {}).get("decision_count")
    ):
        raise DataUnavailable("Strict ranking requires complete, versioned observations and decisions")


def _generate_decision_dates(start: str, end: str, step_days: int) -> list[str]:
    if type(step_days) is not int or step_days <= 0:
        raise ValueError("step_days must be a positive integer")
    cur, finish = date.fromisoformat(start), date.fromisoformat(end)
    if cur.isoformat() != start or finish.isoformat() != end or finish < cur:
        raise ValueError("expected ordered dates in YYYY-MM-DD format")
    while cur.weekday() >= 5:
        cur += timedelta(days=1)
    days = []
    while cur <= finish:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=step_days)
    return days


def _trading_days_between(start: str, end: str) -> list[str]:
    """Legacy weekday schedule for archived studies, never proof of a quote."""
    return _generate_decision_dates(start, end, 1)


def _buy_and_hold_curve(symbol, ccy, start, end, initial_cash_cny, *, tape=None, days=None):
    tape = tape or DailyTape.from_workspace()
    days = days or tape.sessions([symbol], start, end)
    units = None
    curve = []
    for d in days:
        at = cutoff(d)
        bar = tape.first_print(symbol, d)
        if units is None:
            if bar is None:
                curve.append((d, initial_cash_cny))
                continue
            if bar.market_at is None:
                raise DataUnavailable("benchmark requires an execution timestamp")
            units = initial_cash_cny / tape.unit_price(bar, bar.market_at) / tape.fx(ccy, bar.market_at)
        price = tape.unit_price(tape.mark(symbol, at), at)
        curve.append((d, round(units * price * tape.fx(ccy, at), 2)))
    return curve


def _build_benchmark_curves(start, end, initial_cash_cny, assets=None, *, tape=None, days=None):
    """The scheduled passive benchmark buys each sleeve on its first observed session."""
    from openinvest.core.paper_trade_simulator import get_asset_currency

    assets = assets or ["NDQ.AX", "GC=F", "510300.SS"]
    tape = tape or DailyTape.from_workspace()
    days = days or tape.sessions(assets, start, end)
    if not days:
        raise DataUnavailable("no common valuation dates")
    curves = {
        "纯现金": [(d, initial_cash_cny) for d in days],
        "余额宝": [(d, initial_cash_cny * (1 + 0.013 / 252) ** i) for i, d in enumerate(days)],
    }

    def basket(symbols):
        per = initial_cash_cny / len(symbols)
        legs = [
            dict(_buy_and_hold_curve(s, get_asset_currency(s), start, end, per, tape=tape, days=days))
            for s in symbols
        ]
        return [(d, round(sum(leg[d] for leg in legs), 2)) for d in days]

    curves["buy_hold"] = basket(assets)
    if "510300.SS" in assets:
        curves["沪深300"] = basket(["510300.SS"])
    legacy = ["NDQ.AX", "GC=F", "AAPL", "510300.SS"]
    if set(legacy) <= set(assets):
        curves["等权组合"] = basket(legacy)
    return curves


def _safe_close(symbol, date_str):
    """Historical helper for archived callers, never opens the live provider."""
    row = DailyTape.from_workspace().version(symbol, date_str, cutoff(date_str))
    return row.close if row else None


def _valuation(sim, tape, day):
    """Always use the state reached at this point, including settled earlier orders."""
    at = cutoff(day)
    books = sim.account.holdings
    prices = {s: tape.unit_price(tape.mark(s, at), at) for s in books}
    currencies = {c for c, v in sim.account.cash.items() if v} | {v["ccy"] for v in books.values()}
    rates = {c: tape.fx(c, at) for c in sorted(currencies)}
    value = sim.mark_to_market(day, prices=prices, rates=rates)
    return value, prices, rates


def _portfolio(sim, tape, day):
    nav, prices, rates = _valuation(sim, tape, day)
    return json.dumps(
        {
            "domain": "simulated_paper_only",
            "cash": dict(sim.account.cash),
            "holdings": sim.serialized_holdings(),
            "marks_native": prices,
            "rates_to_cny": rates,
            "nav_cny": nav,
        },
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    )


@dataclass
class _Pending:
    symbol: str
    day: str
    verdict: dict
    clock: ResponseClock
    event: dict


def _schedule(day, symbol, verdict, response, decision_lag, notification_lag):
    """Missing receipt is explicit. Modeled receipts are never claimed as delivery evidence."""
    info = cutoff(day)
    if "information_at" in verdict and stamp(verdict["information_at"]) != info:
        raise ValueError("information cutoff does not match the daily replay clock")
    decision = stamp(verdict["decision_at"]) if "decision_at" in verdict else info + decision_lag
    notified = decision + notification_lag
    if "notification_accepted_at" in verdict:
        receipt = verdict["notification_accepted_at"]
        notified = stamp(receipt) if receipt is not None else None
    deadline = stamp(verdict["expires_at"]) if "expires_at" in verdict else None
    clock = ResponseClock(info, decision, notified, response, deadline)
    event = dict(
        symbol=symbol,
        decision_date=day,
        action=verdict["verdict"],
        **clock.record(),
        decision_mode="supplied" if "decision_at" in verdict else "modeled",
        receipt_mode="supplied" if "notification_accepted_at" in verdict else "modeled",
        status="pending",
        execution_at=None,
    )
    return _Pending(symbol, day, dict(verdict), clock, event)


def _settle(sim, pending, tape, day):
    from openinvest.core.paper_trade_simulator import PaperFillQuote, get_asset_currency

    at = cutoff(day)
    ready = []
    for order in list(pending.values()):
        bar = tape.first_print(order.symbol, day)
        clock = order.clock
        if (
            bar
            and day > order.day
            and bar.market_at
            and clock.permits(sampled_at=bar.market_at, visible_at=bar.visible_at, as_of=at)
        ):
            ready.append((order, bar))
        elif clock.expires_at is not None and clock.expires_at <= at:
            order.event.update(status="expired")
            sim.skip(order.day, order.symbol, "expired before a qualified post-receipt quote")
            del pending[order.symbol]
    for order, bar in sorted(ready, key=lambda pair: pair[1].visible_at):
        when = bar.visible_at
        currency = get_asset_currency(order.symbol)
        allocation = str(order.verdict.get("alloc_currency") or "CNY").upper()
        # Rates learned between a posting and our receipt cannot reprice that posting.
        quote = PaperFillQuote(
            day,
            tape.unit_price(bar, bar.market_at),
            tape.fx(currency, bar.market_at),
            tape.fx(allocation, bar.market_at),
        )
        tx = sim.execute_verdict(order.day, order.symbol, order.verdict, fill_quote=quote)
        order.event.update(
            status="filled" if tx.action in ("BUY", "SELL") else "skipped",
            execution_at=when.isoformat() if tx.execution_date else None,
            fill_market_at=bar.market_at.isoformat(),
            fill_visible_at=when.isoformat(),
            fill_source=bar.source,
            execution_date=tx.execution_date,
            reason=tx.note,
        )
        del pending[order.symbol]


def _replay_signals(path):
    """One frozen decision stream; no invocation of a model or network."""
    data = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            day, symbol = row.pop("date"), row.pop("symbol")
            if symbol in data.setdefault(day, {}):
                raise ValueError(f"Duplicate signal: {day} {symbol}")
            data[day][symbol] = row

    def provide(day, assets, **_):
        return {"verdicts": {s: data[day][s] for s in assets if s in data.get(day, {})}}

    return provide


def run_walk_forward(
    start: str,
    end: str,
    step_days: int,
    assets: list[str],
    initial_cash_cny: float = 100_000.0,
    output_path: Path | None = None,
    *,
    tape: DailyTape | None = None,
    decision_fn=None,
    exploratory: bool = False,
    response_minutes: int = 120,
    decision_seconds: int = 0,
    notification_seconds: int = 0,
    decisions_path: Path | None = None,
    out_subdir: str = ".backtest",
) -> dict:
    """Advance by session, settle earlier decisions, then decide and mark."""
    from scripts.backtest_runner import require_workspace, output_in_workspace

    root = require_workspace()
    if type(exploratory) is not bool:
        raise ValueError("exploratory must be boolean")
    if (
        not assets
        or len(set(assets)) != len(assets)
        or not all(isinstance(s, str) and s.strip() for s in assets)
    ):
        raise ValueError("distinct assets are required")
    if not math.isfinite(initial_cash_cny) or initial_cash_cny <= 0:
        raise ValueError("positive initial cash required")
    if any(
        type(lag) is not int or lag < 0 for lag in (response_minutes, decision_seconds, notification_seconds)
    ):
        raise ValueError("clock delays must be nonnegative integers")
    if output_path is not None:
        output_path = output_in_workspace(Path(output_path))
    if decisions_path is not None:
        if decision_fn is not None:
            raise ValueError("choose one decision source")
        source = output_in_workspace(Path(decisions_path))
        if source == output_path:
            raise ValueError("cannot overwrite frozen decisions")
        decision_fn = _replay_signals(source)
    schedule = _generate_decision_dates(start, end, step_days)
    scheduled = set(schedule)
    if not scheduled:
        raise ValueError("empty decision schedule")
    tape = tape or DailyTape.from_workspace(exploratory=exploratory)
    tape.check_scope(root)
    if tape.exploratory != exploratory:
        raise DataUnavailable("strict mode rejects a final snapshot; specify exploratory=True to study it")
    days = tape.sessions(assets, start, end)
    if len(days) < 2:
        raise DataUnavailable("two or more actual market sessions required")
    if any(
        bar is not None and bar.market_at is None
        for d in days
        for s in assets
        for bar in (tape.first_print(s, d),)
    ):
        raise DataUnavailable("missing execution timestamp for a tradable session")
    from openinvest.core.paper_trade_simulator import PaperTradeSimulator
    from openinvest.core.strategy_metrics import evaluate_strategy

    if decision_fn is None:
        from scripts.backtest_committee import run_one_day

        def decision_fn(d, symbols, **kw):
            return run_one_day(d, symbols, tape=tape, exploratory=exploratory, out_subdir=out_subdir, **kw)

    sim = PaperTradeSimulator(start, initial_cash_cny, require_fill=True)
    sim.account.daily_values.clear()
    pending = {}
    events = []
    incomplete = []
    waiting = []
    absent = [[d, s] for d in schedule for s in assets if tape.first_print(s, d) is None]
    decision_count = 0
    for day in days:
        _settle(sim, pending, tape, day)
        tradable = [s for s in assets if tape.first_print(s, day) and s not in pending]
        if day in scheduled:
            waiting.extend([day, s] for s in assets if s in pending and tape.first_print(s, day))
        if day in scheduled and tradable:
            decision = decision_fn(
                day, tradable, resume=False, portfolio_summary_override=_portfolio(sim, tape, day)
            )
            verdicts = decision["verdicts"]
            for sym in tradable:
                decision_count += 1
                row = verdicts.get(sym)
                if not row or row.get("error") or row.get("skipped") or "verdict" not in row:
                    incomplete.append([day, sym])
                    sim.skip(day, sym, "no validated decision")
                    continue
                direction = str(row["verdict"]).upper()
                order = _schedule(
                    day,
                    sym,
                    row,
                    timedelta(minutes=response_minutes),
                    timedelta(seconds=decision_seconds),
                    timedelta(seconds=notification_seconds),
                )
                if direction == "HOLD":
                    sim.execute_verdict(day, sym, row)
                    continue
                amount = float(row.get("alloc_cny") or 0)
                if (
                    direction not in {"BUY", "ACCUMULATE", "TRIM", "SELL"}
                    or isinstance(row.get("alloc_cny"), bool)
                    or not math.isfinite(amount)
                    or not amount
                ):
                    incomplete.append([day, sym])
                    sim.skip(day, sym, "invalid or zero action")
                    continue
                signal = tape.version(sym, day, order.clock.information_at)
                order.event.update(
                    signal_market_at=signal.market_at.isoformat() if signal.market_at else None,
                    signal_visible_at=signal.visible_at.isoformat(),
                    signal_source=signal.source,
                    signal_close=signal.close,
                )
                events.append(order.event)
                if order.clock.notified_at is None:
                    order.event.update(status="not_accepted")
                    sim.skip(day, sym, "no notification acceptance")
                else:
                    pending[sym] = order
        nav, _, _ = _valuation(sim, tape, day)
        sim.account.daily_values.append((day, nav))
    for order in pending.values():
        order.event.update(status="unfilled_end")
        sim.skip(order.day, order.symbol, "no eligible quote before horizon")

    benchmarks = _build_benchmark_curves(start, end, initial_cash_cny, assets, tape=tape, days=days)
    metrics = evaluate_strategy(sim.account.daily_values, sim.account.transactions, benchmarks)
    result = {
        "config": dict(
            start=start,
            end=end,
            step_days=step_days,
            assets=assets,
            initial_cash_cny=initial_cash_cny,
            response_minutes=response_minutes,
            decision_seconds=decision_seconds,
            notification_seconds=notification_seconds,
        ),
        "validation": {
            "engine": ENGINE,
            "mode": "exploratory" if exploratory else "strict",
            "price_vintage": "unverified_final_snapshot" if exploratory else "observed_by_cutoff",
            "market_sha256": tape.digest,
            "real_performance": False,
            "timing_assumption": "Supplied clocks or modeled delays. Receipt is not proof of delivery.",
            "decision_evidence": "Simulation inputs only. Signal origin and model knowledge not independently verified.",
            "provenance": (
                "Final snapshot: historical availability and revision history unverified"
                if exploratory
                else "As-of on supplied version records; upstream accuracy not attested"
            ),
            "execution": "first eligible later daily observation; UTC end-of-day information",
            "limits": "Simulated fills. Last visible holiday marks. No bank spread, slippage or cash interest.",
        },
        "coverage": {
            "missing_decisions": incomplete,
            "sessions": len(days),
            "decision_count": decision_count,
            "scheduled_dates": schedule,
            "no_fresh_quote": absent,
            "awaiting_previous_order": waiting,
        },
        "execution_events": events,
        "metrics": metrics,
        "simulator": sim.serialize(),
        "benchmark_curves": benchmarks,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
    return result


def main():
    from scripts.backtest_runner import DEFAULT_WORKSPACE, prepare_workspace

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--step", type=int, default=7)
    parser.add_argument("--assets", required=True)
    parser.add_argument("--initial-cash", type=float, default=100_000.0)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--decisions", type=Path, help="Frozen JSONL inside the workspace")
    parser.add_argument("--response-minutes", type=int, default=120)
    parser.add_argument("--decision-seconds", type=int, default=0)
    parser.add_argument("--notification-seconds", type=int, default=0)
    parser.add_argument("--exploratory", action="store_true", help="Unverified final snapshots only")
    args = parser.parse_args()
    prepare_workspace(args.workspace)
    r = run_walk_forward(
        args.start,
        args.end,
        args.step,
        [s.strip() for s in args.assets.split(",") if s.strip()],
        initial_cash_cny=args.initial_cash,
        output_path=args.out,
        decisions_path=args.decisions,
        response_minutes=args.response_minutes,
        decision_seconds=args.decision_seconds,
        notification_seconds=args.notification_seconds,
        exploratory=args.exploratory,
    )
    print(
        json.dumps(
            {"validation": r["validation"], "metrics": r["metrics"], "coverage": r["coverage"]},
            ensure_ascii=False,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
