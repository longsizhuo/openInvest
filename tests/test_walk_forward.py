"""Historical replay invariants. Inputs are temporary synthetic observations only."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys

import pytest

from openinvest.calc.decision_clock import ResponseClock
from openinvest.calc.strategy_metrics import max_drawdown_pct, total_return_pct
from openinvest.core.paper_trade_simulator import PaperFillQuote, PaperTradeSimulator
from scripts.backtest_market import DailyBar, DailyTape, DataUnavailable, cutoff
from scripts.run_walk_forward import run_walk_forward, require_rankable
from tests.backtest_workspace import bind_workspace

DAYS = ("2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09")
SYM = "510300.SS"


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    return bind_workspace(monkeypatch, tmp_path)


def row(day, price, *, hour=8, visible=None, symbol=SYM):
    t = datetime.fromisoformat(f"{day}T{hour:02}:00:00+00:00")
    return DailyBar(symbol, day, price, visible or t, "synthetic:fixture", t)


def tape(prices):
    return DailyTape(row(d, p) for d, p in zip(DAYS, prices))


def replay(market, last=DAYS[2], instructions=None, **options):
    if instructions is None:
        instructions = {DAYS[0]: {"verdict": "BUY", "alloc_cny": 1000}}

    def decide(day, symbols, **_):
        return {"verdicts": {SYM: instructions.get(day, {"verdict": "HOLD"})}}

    return run_walk_forward(
        DAYS[0], last, 1, [SYM], initial_cash_cny=1000, tape=market, decision_fn=decide, **options
    )


@pytest.mark.parametrize(
    "prices,orders,expected,ret,drawdown",
    [
        ([50, 100, 110], {1: 1000}, [1000, 1000, 1100], 10, 0),
        ([50, 100, 110], {1: 1000, 2: -1100}, [1000, 1000, 1100], 10, 0),
        ([50, 100, 110], {1: 1000, 2: -550}, [1000, 1000, 1100], 10, 0),
        ([70, 80, 100], {2: 1000}, [1000, 1000, 1000], 0, 0),
        ([100, 100, 50], {1: 1000, 2: -500}, [1000, 1000, 500], -50, 50),
        ([100, 50, 80], {0: 500, 1: 500}, [1000, 750, 1200], 20, 25),
        ([100, 101, 100], {}, [1000, 1000, 1000], 0, 0),
    ],
)
def test_fixed_fill_history_is_not_repriced_with_final_balances(
    monkeypatch, prices, orders, expected, ret, drawdown
):
    # Keep old immediate fill timing ONLY for this accounting control.
    sim = PaperTradeSimulator(DAYS[0], 1000)
    price = dict(zip(DAYS, prices))
    monkeypatch.setattr(sim, "_get_price", lambda sym, d: price[d])
    for i, amount in orders.items():
        sim.execute_verdict(DAYS[i], SYM, {"verdict": "BUY" if amount > 0 else "TRIM", "alloc_cny": amount})
    path = [(d, sim.mark_to_market(d)) for d in DAYS[:3]]
    assert [v for _, v in path] == expected
    assert total_return_pct(path) == ret
    assert max_drawdown_pct(path) == drawdown


def test_first_eligible_bar_not_the_signal_bar(workspace):
    r = replay(tape([100, 120]), last=DAYS[1])
    assert r["metrics"]["total_return_pct"] == 0
    tx = r["simulator"]["transactions"][0]
    assert (tx["decision_date"], tx["execution_date"], tx["price"]) == (DAYS[0], DAYS[1], 120)
    (event,) = r["execution_events"]
    assert event["status"] == "filled"
    assert datetime.fromisoformat(event["earliest_at"]) == cutoff(DAYS[0]) + timedelta(hours=2)
    assert event["execution_at"] > event["earliest_at"]
    require_rankable(r)


def test_settle_mark_and_present_the_actual_predecision_state(workspace):
    books = []

    def provider(day, symbols, *, resume, portfolio_summary_override):
        books.append(json.loads(portfolio_summary_override))
        amounts = {DAYS[0]: ("BUY", 1000), DAYS[1]: ("TRIM", -550)}
        action, amount = amounts.get(day, ("HOLD", 0))
        return {"verdicts": {SYM: {"verdict": action, "alloc_cny": amount}}}

    result = run_walk_forward(
        DAYS[0], DAYS[3], 1, [SYM], 1000, decision_fn=provider, tape=tape([50, 100, 110, 55])
    )
    assert [v for _, v in result["simulator"]["daily_values"]] == [1000, 1000, 1100, 825]
    assert result["metrics"]["max_drawdown_pct"] == 25
    assert books[0]["holdings"] == {}
    assert books[1]["holdings"][SYM]["units"] == 10
    assert books[2]["holdings"][SYM]["units"] == 5
    assert books[2]["cash"]["CNY"] == 550


def test_multiple_settlements_same_session_follow_visible_time(workspace):
    market = DailyTape(
        [row(day, 100, symbol=s, hour=h) for day in DAYS[:2] for s, h in [(SYM, 10), ("510500.SS", 7)]]
    )

    def both(d, assets, **kwargs):
        return {
            "verdicts": {
                s: {"verdict": "BUY", "alloc_cny": 1000} if d == DAYS[0] else {"verdict": "HOLD"}
                for s in assets
            }
        }

    r = run_walk_forward(DAYS[0], DAYS[1], 1, [SYM, "510500.SS"], 1000, tape=market, decision_fn=both)
    assert set(r["simulator"]["final_holdings"]) == {"510500.SS"}
    assert r["metrics"]["n_skips"] == 1


def test_no_order_without_receipt_or_after_expiry_or_beyond_tape(workspace):
    cases = [
        ({"notification_accepted_at": None}, "not_accepted"),
        ({"expires_at": "2026-01-06T08:00:00+00:00"}, "expired"),
        ({"notification_accepted_at": "2026-01-07T14:00:00+00:00"}, "unfilled_end"),
    ]
    for timing, reason in cases:
        r = replay(
            tape([100, 120, 130]), instructions={DAYS[0]: {"verdict": "BUY", "alloc_cny": 100, **timing}}
        )
        assert r["execution_events"][0]["status"] == reason
        assert not r["simulator"]["final_holdings"]
        assert r["metrics"]["n_buys"] == 0
    late = replay(tape([100, 110, 120]), instructions={DAYS[2]: {"verdict": "BUY", "alloc_cny": 100}})
    assert late["execution_events"][0]["status"] == "unfilled_end"
    assert late["metrics"]["total_return_pct"] == 0


def test_latency_starts_at_acceptance_and_rejects_pre_due_even_if_ingestion_lags(workspace):
    t = datetime.fromisoformat(DAYS[1] + "T06:00:00+00:00")
    bars = [row(DAYS[0], 100), row(DAYS[1], 1, hour=7, visible=t + timedelta(hours=4)), row(DAYS[2], 120)]
    request = {
        "verdict": "BUY",
        "alloc_cny": 1000,
        "decision_at": (t - timedelta(minutes=10)).isoformat(),
        "notification_accepted_at": t.isoformat(),
    }
    r = replay(DailyTape(bars), instructions={DAYS[0]: request})
    (event,) = r["execution_events"]
    assert event["earliest_at"] == (t + timedelta(hours=2)).isoformat()
    assert event["execution_date"] == DAYS[2]
    assert r["simulator"]["transactions"][0]["price"] == 120
    request["notification_accepted_at"] = (t - timedelta(hours=2)).isoformat()
    with pytest.raises(ValueError, match="notification"):
        replay(DailyTape(bars), instructions={DAYS[0]: request})


def test_seeded_delays_apply_to_the_whole_clock(workspace):
    market = tape([100, 120, 98])
    result = replay(market, decision_seconds=60, notification_seconds=6 * 3600)
    (event,) = result["execution_events"]
    assert event["execution_date"] == DAYS[2]
    assert datetime.fromisoformat(event["earliest_at"]) == cutoff(DAYS[0]) + timedelta(hours=8, minutes=1)
    for bad in [0, -2, True]:
        with pytest.raises(ValueError):
            run_walk_forward(DAYS[0], DAYS[1], bad, [SYM], tape=market)


def test_execution_clock_enforces_information_and_receipt_order():
    t = cutoff(DAYS[0])
    with pytest.raises(ValueError):
        ResponseClock(t, t - timedelta(seconds=1), t, timedelta(hours=2))
    with pytest.raises(ValueError):
        ResponseClock(t, t, t, timedelta(seconds=-1))
    with pytest.raises(ValueError):
        ResponseClock(t.replace(tzinfo=None), t, t, timedelta(0))
    missing = ResponseClock(t, t, None, timedelta(minutes=120))
    assert not missing.permits(sampled_at=t, visible_at=t, as_of=t)
    instant = ResponseClock(t, t, t, timedelta(0))
    assert not instant.permits(sampled_at=t, visible_at=t, as_of=t)
    due = ResponseClock(t, t, t, timedelta(hours=2))
    at = t + timedelta(hours=2)
    assert due.permits(sampled_at=at, visible_at=at, as_of=at)
    assert not due.permits(sampled_at=at, visible_at=at + timedelta(seconds=1), as_of=at)


def test_forward_only_simulator_rejects_legacy_immediate_fill():
    s = PaperTradeSimulator(DAYS[0], 1000, require_fill=True)
    action = {"verdict": "BUY", "alloc_cny": 1000}
    with pytest.raises(ValueError, match="requires"):
        s.execute_verdict(DAYS[0], SYM, action)
    with pytest.raises(ValueError):
        s.execute_verdict(DAYS[0], SYM, action, fill_quote=PaperFillQuote(DAYS[0], 100, 1, 1))
    s.execute_verdict(DAYS[0], SYM, action, fill_quote=PaperFillQuote(DAYS[2], 100, 1, 1))
    assert s.mark_to_market(DAYS[1], prices={SYM: 500}, rates={"CNY": 1}) == 1000
    with pytest.raises(ValueError, match="Backdated"):
        s.execute_verdict(DAYS[0], SYM, action, fill_quote=PaperFillQuote(DAYS[1], 200, 1, 1))


def test_unverified_snapshot_never_ranks(workspace):
    snapshot = DailyTape.from_closes({SYM: dict(zip(DAYS, [100, 120, 115]))})
    with pytest.raises(DataUnavailable, match="exploratory"):
        replay(snapshot)
    r = replay(snapshot, exploratory=True)
    assert r["validation"]["price_vintage"] == "unverified_final_snapshot"
    assert r["validation"]["real_performance"] is False
    with pytest.raises(DataUnavailable, match="ranking"):
        require_rankable(r)
    with pytest.raises(DataUnavailable):
        require_rankable({"metrics": r["metrics"]})


def test_partial_or_failed_replay_is_not_a_reward(workspace):
    r = replay(tape([100, 110, 120]), instructions={DAYS[0]: {"error": "synthetic"}})
    assert r["coverage"]["missing_decisions"] == [[DAYS[0], SYM]]
    with pytest.raises(DataUnavailable):
        require_rankable(r)

    def fail(*a, **kw):
        raise RuntimeError("fixture failed")

    with pytest.raises(RuntimeError, match="fixture failed"):
        run_walk_forward(DAYS[0], DAYS[2], 1, [SYM], decision_fn=fail, tape=tape([1, 2, 3]))


def test_revision_cannot_reprice_the_prior_decision_or_execution(workspace):
    original = replace(row(DAYS[0], 100), high=102.0, low=98.0, volume=500)
    change = replace(original, close=105, high=110, low=99, volume=800, visible_at=cutoff(DAYS[1]))
    second = row(DAYS[1], 120)
    late = replace(second, close=999, visible_at=cutoff(DAYS[2]))
    t = DailyTape([change, original, late, second, row(DAYS[2], 110)])
    assert t.version(SYM, DAYS[0], cutoff(DAYS[0])).close == 100
    assert t.version(SYM, DAYS[0], cutoff(DAYS[1])).close == 105
    before = t.history(SYM, DAYS[0])
    assert before.iloc[0].tolist() == [100.0, 102.0, 98.0, 500.0]
    assert t.history(SYM, DAYS[1]).iloc[0].tolist() == [105.0, 110.0, 99.0, 800.0]
    r = replay(t)
    assert r["simulator"]["transactions"][0]["price"] == 120
    assert r["simulator"]["daily_values"][1][1] == 1000
    from scripts.backtest_committee import _patch_tools_to_date
    from openinvest.db.market_store import MarketStore
    from openinvest.utils import exchange_fee

    with _patch_tools_to_date(DAYS[0], tape=t):
        assert MarketStore(lazy=True).get_history_df(SYM).equals(before)
        assert exchange_fee.get_history_data(SYM, "2y").equals(before)
        assert exchange_fee.get_history_data("NO-SUCH-SYMBOL", "1y").empty
        assert exchange_fee.get_history_data(SYM, "1y", as_of_date="2026-01-04").empty


def test_db_asof_reads_real_version_rows_and_never_the_final_value(workspace):
    for day, value in ((DAYS[0], 100), (DAYS[1], 120)):
        workspace.save_generic_price(SYM, day, value, high=value + 1, low=value - 1, volume=20)
    with workspace.conn as c:
        c.execute("UPDATE daily_price_versions SET observed_at=date||'T18:00:00Z'")
    original = DailyTape.from_workspace()
    workspace.save_generic_price(SYM, DAYS[0], 105, high=110, low=97, volume=30)
    with workspace.conn as c:
        c.execute("UPDATE daily_price_versions SET observed_at=? WHERE close=105", (DAYS[1] + "T09:00:00Z",))
    revised = DailyTape.from_workspace()
    assert original.digest != revised.digest
    assert revised.history(SYM, DAYS[0]).equals(original.history(SYM, DAYS[0]))
    assert revised.history(SYM, DAYS[0]).iloc[0]["Close"] == 100
    assert revised.history(SYM, DAYS[1]).iloc[0]["Close"] == 105
    assert DailyTape.from_workspace(exploratory=True).history(SYM, DAYS[0]).iloc[0]["Close"] == 105
    from scripts.backtest_committee import _patch_tools_to_date
    from openinvest.utils import exchange_fee

    with _patch_tools_to_date(DAYS[0]):
        assert exchange_fee.get_history_data(SYM, "1y")["Close"].tolist() == [100]
    # Database acquisition alone does not document the market timestamp of a fill.
    with pytest.raises(DataUnavailable, match="execution timestamp"):
        replay(revised, last=DAYS[1])


def test_strict_missing_or_ambiguous_versions_block(workspace):
    first = row(DAYS[0], 100)
    with pytest.raises(DataUnavailable):
        DailyTape([first, replace(first, close=400)])
    for bad in (None, first.visible_at.replace(tzinfo=None), first.market_at - timedelta(minutes=1)):
        with pytest.raises(DataUnavailable):
            replace(first, visible_at=bad)
    with pytest.raises(DataUnavailable):
        replace(first, source="")
    with pytest.raises(DataUnavailable):
        replay(DailyTape([replace(first, visible_at=cutoff(DAYS[1])), row(DAYS[1], 110), row(DAYS[2], 101)]))
    with pytest.raises(DataUnavailable):
        replay(DailyTape([row(DAYS[0], 100, symbol="AAPL")]))
    workspace.save_generic_price(SYM, DAYS[0], 100)
    with workspace.conn as c:
        c.execute("DELETE FROM daily_price_versions")
    strict = DailyTape.from_workspace()
    assert strict.history(SYM, DAYS[0]).empty
    with pytest.raises(DataUnavailable):
        replay(strict)
    with pytest.raises(DataUnavailable):
        DailyTape.from_workspace().mark(SYM, cutoff(DAYS[0]))


def test_no_stale_or_cross_currency_fill(workspace):
    # Tuesday is missing. A Monday observation can never be a Tuesday trade.
    market = DailyTape([row(DAYS[0], 50), row(DAYS[2], 130)])
    r = replay(market)
    assert [v[0] for v in r["simulator"]["daily_values"]] == [DAYS[0], DAYS[2]]
    assert r["execution_events"][0]["execution_date"] == DAYS[2]
    no_fx = DailyTape(row(day, 70, symbol="AAPL") for day in DAYS)
    with pytest.raises(DataUnavailable):
        run_walk_forward(
            DAYS[0],
            DAYS[2],
            1,
            ["AAPL"],
            tape=no_fx,
            decision_fn=lambda *a, **k: {"verdicts": {"AAPL": {"verdict": "BUY", "alloc_cny": 200}}},
        )


def test_same_gold_legs_and_fixed_fee_on_both_paths(workspace):
    bars = [row(d, p, symbol="GC=F") for d, p in zip(DAYS, [90, 100, 110, 95, 105])]
    bars += [row(d, 7, symbol="USDCNY=X", hour=6) for d in DAYS]
    market = DailyTape(bars)

    def decisions(day, syms, **kw):
        order = {DAYS[0]: ("BUY", 700), DAYS[1]: ("TRIM", -770)}.get(day, ("HOLD", 0))
        return {"verdicts": {"GC=F": dict(verdict=order[0], alloc_cny=order[1])}}

    r = run_walk_forward(DAYS[0], DAYS[2], 1, ["GC=F"], 700, tape=market, decision_fn=decisions)
    buy, sale = r["simulator"]["transactions"][:2]
    assert buy["price"] == 700 and sale["price"] == 770
    assert sale["cny_value"] == pytest.approx(770 * (1 - 0.0038))
    assert r["simulator"]["daily_values"][-1][1] == round(770 * (1 - 0.0038), 2)
    assert r["benchmark_curves"]["buy_hold"][-1][1] == round(700 * 110 / 90, 2)


def cli(*args, env=None):
    return subprocess.run(
        [sys.executable, "-m", "scripts.backtest_runner", *map(str, args)],
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
    )


def test_documented_cli_and_function_are_identical(tmp_path, workspace):
    times = [row(d, p) for d, p in zip(DAYS, [100, 120, 115])]
    signal = {DAYS[0]: dict(verdict="BUY", alloc_cny=1000)}
    direct = replay(DailyTape(times), instructions=signal)
    from dataclasses import asdict

    with (tmp_path / "db/replay.jsonl").open("w") as fd:
        for x in times:
            print(json.dumps(asdict(x), default=str), file=fd)
    signals = [dict(date=d, symbol=SYM, **signal.get(d, dict(verdict="HOLD"))) for d in DAYS[:3]]
    (tmp_path / "signals.jsonl").write_text("".join(json.dumps(s) + "\n" for s in signals))
    params = [
        "--workspace",
        tmp_path,
        "--skip-warmup",
        "--walk-forward",
        "--assets",
        SYM,
        "--start",
        DAYS[0],
        "--end",
        DAYS[2],
        "--step",
        "1",
        "--initial-cash",
        "1000",
        "--decisions",
        "signals.jsonl",
        "--out",
        "result.json",
    ]
    proc = cli(*params)
    assert proc.returncode == 0, proc.stderr
    saved = json.loads((tmp_path / "result.json").read_text())
    assert saved == json.loads(json.dumps(direct))
    assert saved["execution_events"][0]["execution_date"] == DAYS[1]


def test_documented_cli_cannot_downgrade_missing_evidence(tmp_path, workspace):
    for d, p in zip(DAYS, [100, 120]):
        workspace.save_generic_price(SYM, d, p)
    (tmp_path / "signals.jsonl").write_text(
        '{"date":"2026-01-05","symbol":"510300.SS","verdict":"BUY","alloc_cny":1000}\n'
        '{"date":"2026-01-06","symbol":"510300.SS","verdict":"HOLD"}\n'
    )
    args = [
        "--workspace",
        tmp_path,
        "--walk-forward",
        "--skip-warmup",
        "--start",
        DAYS[0],
        "--end",
        DAYS[1],
        "--step",
        1,
        "--assets",
        SYM,
        "--decisions",
        "signals.jsonl",
        "--out",
        "example.json",
    ]
    strict = cli(*args)
    assert strict.returncode and "DataUnavailable" in strict.stderr
    assert not (tmp_path / "example.json").exists()
    exploratory = cli(*args, "--exploratory")
    assert exploratory.returncode == 0, exploratory.stderr
    r = json.loads((tmp_path / "example.json").read_text())
    assert r["validation"]["mode"] == "exploratory"
    assert "unverified_final_snapshot" in exploratory.stdout
    with pytest.raises(DataUnavailable):
        require_rankable(r)


def test_original_dca_weekly_schedule_no_weekday_index_stride(workspace):
    from scripts.run_walk_forward import _generate_decision_dates, _trading_days_between

    weekly = _generate_decision_dates("2025-01-01", "2026-03-20", 7)
    assert weekly[:8] == [
        "2025-01-01",
        "2025-01-08",
        "2025-01-15",
        "2025-01-22",
        "2025-01-29",
        "2025-02-05",
        "2025-02-12",
        "2025-02-19",
    ]
    assert weekly[1] != _trading_days_between("2025-01-01", "2026-03-20")[7]
    assert _generate_decision_dates("2026-01-03", "2026-01-12", 7) == ["2026-01-05", "2026-01-12"]
    assert _generate_decision_dates("2026-01-09", "2026-01-16", 2) == [
        "2026-01-09",
        "2026-01-13",
        "2026-01-15",
    ]


@pytest.mark.parametrize("gap", [False, True])
def test_dca_legs_calendar_holidays_and_last_conversion_without_borrowing(workspace, gap):
    from scripts.run_walk_forward import _generate_decision_dates, _trading_days_between

    assets = ["GC=F", SYM, "NDQ.AX"]
    first, end = "2025-01-01", "2025-02-20"
    planned = _generate_decision_dates(first, end, 7)
    sessions = _trading_days_between(first, end)
    omissions = {(SYM, "2025-01-08"), ("NDQ.AX", "2025-01-16")} if gap else set()
    tape = DailyTape(
        DailyBar(s, d, p, cutoff(d), "test", cutoff(d))
        for s, p in zip(assets + ["USDCNY=X", "AUDCNY=X"], [2800, 4, 47, 7, 4.5])
        for d in sessions
        if (s, d) not in omissions
    )
    per = 100000 / 8 / 3

    def provider(d, symbols, **kwargs):
        return {"verdicts": {s: dict(verdict="ACCUMULATE", alloc_cny=per) for s in symbols}}

    r = run_walk_forward(first, end, 7, assets, tape=tape, decision_fn=provider)
    assert r["coverage"]["scheduled_dates"] == planned
    assert r["coverage"]["no_fresh_quote"] == ([["2025-01-08", SYM]] if gap else [])
    fills = r["simulator"]["transactions"]
    assert len(fills) == (23 if gap else 24)
    assert all(t["action"] == "BUY" for t in fills)
    assert all(
        t["execution_date"]
        == next(d for d in sessions if d > t["decision_date"] and (t["asset"], d) not in omissions)
        for t in fills
    )
    assert all(t["cny_value"] == pytest.approx(per, abs=1e-9) for t in fills)
    assert sum(t["cny_value"] for t in fills) == pytest.approx(100000 - per * int(gap), abs=1e-8)
    assert all(x >= 0 for x in r["simulator"]["final_cash"].values())
    assert r["simulator"]["final_cash"]["CNY"] == pytest.approx(per * int(gap), abs=1e-8)
    assert all(value == 100000 for _, value in r["simulator"]["daily_values"])


def test_currency_conversion_cannot_rescue_actual_shortfall():
    sim = PaperTradeSimulator(DAYS[0], 999.99, require_fill=True)
    tx = sim.execute_verdict(
        DAYS[0],
        "NDQ.AX",
        {"verdict": "BUY", "alloc_cny": 1000},
        fill_quote=PaperFillQuote(DAYS[1], 47, 4.5, 1),
    )
    assert tx.action == "SKIP"
    assert not sim.account.holdings and sim.account.cash["CNY"] == 999.99


def test_strict_partial_sql_history_is_not_a_holiday(workspace):
    for day, p in zip(DAYS, [100, 101, 102]):
        workspace.save_generic_price(SYM, day, p)
    with workspace.conn as c:
        c.execute("UPDATE daily_price_versions SET observed_at=date || 'T18:00:00Z'")
        c.execute("DELETE FROM daily_price_versions WHERE date=?", (DAYS[1],))
    market = DailyTape.from_workspace()
    with pytest.raises(DataUnavailable, match=f"missing observation history for {SYM} on {DAYS[1]}"):
        replay(market)
    assert len(DailyTape.from_workspace(exploratory=True).history(SYM, DAYS[2])) == 3


def test_sql_execution_needs_matching_session_timestamp_and_receipt(workspace):
    for d, p in zip(DAYS, [100, 120]):
        workspace.save_generic_price(SYM, d, p)
    with workspace.conn as c:
        c.execute("UPDATE daily_price_versions SET observed_at=date || 'T18:00:00Z'")

    def completed(day, price, hour):
        return (
            SYM,
            day,
            "2026-01-04",
            "CNY",
            "ETF",
            "Asia/Shanghai",
            price,
            0,
            day + "T07:00:00Z",
            day + f"T{hour:02}:00:00Z",
            99,
        )

    workspace.save_completed_closes([completed(DAYS[0], 100, 8), completed(DAYS[1], 121, 8)])
    with pytest.raises(DataUnavailable, match="execution timestamp"):
        replay(DailyTape.from_workspace(), last=DAYS[1])
    workspace.save_completed_closes([completed(DAYS[1], 120, 9)])
    r = replay(DailyTape.from_workspace(), last=DAYS[1])
    assert r["metrics"]["total_return_pct"] == 0
    (event,) = r["execution_events"]
    assert event["fill_market_at"] == DAYS[1] + "T07:00:00+00:00"
    assert event["execution_at"] == DAYS[1] + "T18:00:00+00:00"
    workspace.save_completed_closes([completed(DAYS[1], 120, 21)])
    with pytest.raises(DataUnavailable, match="execution timestamp"):
        replay(DailyTape.from_workspace(), last=DAYS[1])


def test_benchmark_cannot_use_fx_published_after_initial_posting(workspace):
    rates = [
        row(DAYS[0], 7, symbol="USDCNY=X", hour=6),
        row(DAYS[0], 9, symbol="USDCNY=X", hour=10),
        row(DAYS[1], 10, symbol="USDCNY=X", hour=7),
    ]
    market = DailyTape([row(d, 100, symbol="AAPL", hour=8, visible=cutoff(d)) for d in DAYS[:2]] + rates)
    r = run_walk_forward(
        DAYS[0],
        DAYS[1],
        1,
        ["AAPL"],
        700,
        tape=market,
        decision_fn=lambda d, a, **kw: {"verdicts": {"AAPL": {"verdict": "HOLD"}}},
    )
    assert r["benchmark_curves"]["buy_hold"] == [(DAYS[0], 900), (DAYS[1], 1000)]


def test_two_day_public_wrapped_module_and_python_entry_agree(workspace, tmp_path):
    from dataclasses import asdict

    rows = [row(d, p) for d, p in zip(DAYS, [100, 120])]
    (tmp_path / "db/replay.jsonl").write_text(
        "".join(json.dumps(asdict(x), default=str) + "\n" for x in rows)
    )
    (tmp_path / "signals.jsonl").write_text(
        '{"date":"2026-01-05","symbol":"510300.SS","verdict":"BUY","alloc_cny":1000}\n'
        '{"date":"2026-01-06","symbol":"510300.SS","verdict":"HOLD"}\n'
    )
    common = [
        "--workspace",
        str(tmp_path),
        "--start",
        DAYS[0],
        "--end",
        DAYS[1],
        "--step",
        "1",
        "--initial-cash",
        "1000",
        "--assets",
        SYM,
        "--decisions",
        "signals.jsonl",
    ]
    wrapped = cli(*common, "--walk-forward", "--skip-warmup", "--out", "wrapped.json")
    assert wrapped.returncode == 0, wrapped.stderr
    direct = subprocess.run(
        [sys.executable, "-m", "scripts.run_walk_forward", *common, "--out", "module.json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert direct.returncode == 0, direct.stderr
    api = run_walk_forward(DAYS[0], DAYS[1], 1, [SYM], 1000, decisions_path=Path("signals.jsonl"))
    assert (
        json.loads((tmp_path / "wrapped.json").read_text())
        == json.loads((tmp_path / "module.json").read_text())
        == json.loads(json.dumps(api))
    )
    assert api["simulator"]["transactions"][0]["price"] == 120
    assert api["metrics"]["total_return_pct"] == 0


def test_hold_cannot_claim_a_decision_before_its_information(workspace):
    with pytest.raises(ValueError, match="decision precedes"):
        replay(
            tape([100, 110, 90]),
            instructions={DAYS[0]: {"verdict": "HOLD", "decision_at": DAYS[0] + "T00:00:00Z"}},
        )
