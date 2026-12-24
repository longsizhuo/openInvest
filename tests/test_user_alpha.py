"""A registered action plan, independent user feedback, and an observed market window."""
from datetime import datetime, timedelta, timezone
import json

import pandas as pd
import pytest

from openinvest.calc.user_alpha import make_plan_receipt
from openinvest.core import decision_ledger as ledger
from openinvest.core.memory_store import MemoryStore
from openinvest.db import market_store, trades_db
from openinvest.services import action_plan, user_alpha
from openinvest.utils import exchange_fee

UTC = timezone.utc
BOUND = datetime(2026, 11, 10, 22, tzinfo=UTC)
CLOSE = datetime(2026, 11, 10, 21, tzinfo=UTC)
DID = "2026-11-10/AAPL"


class Clock(datetime):
    moment = BOUND

    @classmethod
    def now(cls, tz=None):
        return cls.moment.astimezone(tz) if tz else cls.moment.replace(tzinfo=None)


@pytest.fixture
def book(monkeypatch, tmp_path):
    monkeypatch.setattr(ledger, "datetime", Clock)
    monkeypatch.setattr(user_alpha, "datetime", Clock)
    monkeypatch.setattr(Clock, "moment", BOUND)
    monkeypatch.setattr(trades_db, "DB_PATH", str(tmp_path / "trades.db"))
    monkeypatch.setattr(market_store, "DB_PATH", str(tmp_path / "market.db"))
    store = market_store.MarketStore()
    monkeypatch.setattr(exchange_fee, "_STORE", store)
    root = MemoryStore().root
    folder = root / ".committee" / "2026-11-10"
    folder.mkdir(parents=True)
    (folder / "AAPL.md").write_text("**Symbol**: AAPL\n**Verdict**: BUY (confidence 0.80)\n")
    receipt = make_plan_receipt(decision_id=DID, context_id=None, symbol="AAPL", action="BUY", opening_units=5,
                                units=2, price=100, fee=1, currency="USD", valuation_at=CLOSE.isoformat(),
                                presented_at=BOUND.isoformat(), instrument_type="EQUITY",
                                price_basis="split_adjusted_close", buy_fee_rate=.005, sell_fee_rate=.01)
    calls = []

    def current_plan():
        calls.append(True)
        return {"rows": [{"plan_receipt": receipt}]}
    monkeypatch.setattr(action_plan, "build_action_plan", current_plan)
    yield root, receipt, calls, store
    store.conn.close()


def prices(*, dividend=0):
    days = pd.to_datetime(["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]).tz_localize("America/New_York")
    frame = pd.DataFrame({"CloseRaw": [99, 100, 100, 102, 102, 103, 110, 108], "Close": [99, 100, 100, 102, 102, 103, 110, 108],
                          "Volume": 1000, "Dividends": [0, 0, 0, 0, 0, 0, dividend, 0], "Stock Splits": 0}, index=days)
    captured = datetime(2026, 11, 19, 22, tzinfo=UTC)
    meta = {"symbol": "AAPL", "currency": "USD", "instrumentType": "EQUITY", "exchangeTimezoneName": "America/New_York",
            "currentTradingPeriod": {"regular": {"start": captured.replace(hour=14, minute=30).timestamp(),
                                                 "end": captured.replace(hour=21).timestamp()}}}
    exchange_fee._save_completed_native_closes("AAPL", frame, meta, captured.isoformat())
    Clock.moment = captured + timedelta(days=1)


def report(book, **kwargs):
    rec = book[1]
    return ledger.record_feedback(DID, "declined", plan_ref=rec["plan_ref"], **kwargs)


def row():
    board = user_alpha.user_alpha_scorecard(window_days=7)
    return board, board["rows"][0]


def test_bind_decline_and_then_explicit_nonexecution(book, monkeypatch):
    _, receipt, calls, _ = book
    first = report(book, idempotency_key="read")
    assert first["plan_receipt"] == receipt
    assert report(book, idempotency_key="read") == first
    # Mutable portfolio or prices no longer participate after the first registration.
    monkeypatch.setattr(action_plan, "build_action_plan", lambda: pytest.fail("looked up a newer plan"))
    ledger.record_feedback(DID, "declined", reason="cost", plan_ref=receipt["plan_ref"])
    with pytest.raises(ValueError, match="another plan"):
        ledger.record_execution(DID, False, plan_ref="a" * 64)
    assert calls == [True]
    assert row()[1]["status"] == "unmatured"
    prices()
    board, r = row()
    assert (r["status"], r["execution_evidence"], r["user_net"]) == ("unavailable", "unknown", None)
    assert r["hold_net"] == pytest.approx(44.5)
    assert r["system_net"] == pytest.approx(61.3)
    assert board["cohorts"]["unknown"]["mean_user_minus_system_pct"] is None
    ledger.record_execution(DID, False)
    board, r = row()
    assert (r["status"], r["execution_evidence"]) == ("scored", "self_reported")
    assert r["user_net"] == r["hold_net"]
    assert r["user_minus_system"] == pytest.approx(-16.8)
    assert board["cohorts"]["self_reported"]["mean_user_minus_system_pct"] == pytest.approx(-8.4)


def fill(mode, **changes):
    from openinvest.jobs.ibkr_autopilot import _fill_evidence

    native = dict(account="test", exec_id="42", date="2026-11-16", sec_type="STK", side="BOT", qty=1,
                  price=104, commission=.75, commission_ccy="USD", execution_time="2026-11-16T19:00:00+00:00",
                  account_mode_evidence={"account": "test", "mode": mode, "source_reference": "fixture"})
    return {"action": "buy", "symbol": "AAPL", "currency": "USD", "units": 1, "price": 104,
            "source": "ibkr_autopilot", **_fill_evidence(native, "test"), **changes}


@pytest.mark.parametrize("mode", ["live", "paper"])
def test_partial_fill_retains_its_domain_and_charge(book, mode):
    root, receipt, _, _ = book
    report(book)
    (root / "portfolio_history.jsonl").write_text(json.dumps(fill(mode)) + "\n")
    ledger.record_execution(DID, True, trade_ids=["history:0"], fill_status="partial", plan_ref=receipt["plan_ref"])
    prices()
    board, r = row()
    evidence = "broker_confirmed" if mode == "live" else "paper"
    assert r["execution_evidence"] == evidence and r["status"] == "scored"
    assert r["feedback_status"] == "declined"
    # 6 shares at 110 net of the 1% exit estimate, less fill cash and the original mark.
    assert r["paper_net" if mode == "paper" else "user_net"] == pytest.approx(48.65)
    assert board["cohorts"][evidence]["paired_count"] == (mode == "live")
    if mode == "paper":
        assert r["user_net"] is r["user_minus_system"] is None


@pytest.mark.parametrize("bad", ["fee", "late", "dividend", "missing_close", "unregistered"])
def test_missing_evidence_never_becomes_zero(book, bad):
    root, receipt, _, store = book
    if bad != "unregistered":
        report(book)
    t = fill("live")
    if bad == "fee":
        t["fee_status"] = "unknown"
        t["source_reference"]["commission"] = None
    if bad == "late":
        t["execution_time"] = "2026-11-23T19:00:00+00:00"
    (root / "portfolio_history.jsonl").write_text(json.dumps(t) + "\n")
    ledger.record_execution(DID, True, trade_ids=["history:0"])
    prices(dividend=1 if bad == "dividend" else 0)
    if bad == "missing_close":
        with store.conn:
            store.conn.execute("DELETE FROM completed_native_closes WHERE day='2026-11-16'")
    _, r = row()
    assert r["status"] == "unavailable" and r["user_net"] is None and r["user_minus_system"] is None
    assert (r["system_net"] is not None) == (bad in ("fee", "late"))


def test_opposing_user_trade_can_be_linked_to_frozen_plan(book):
    root, receipt, _, _ = book
    report(book)
    t = fill("live", action="sell")
    t["source_reference"]["side"] = "SLD"
    (root / "portfolio_history.jsonl").write_text(json.dumps(t) + "\n")
    ledger.record_execution(DID, True, trade_ids=["history:0"], plan_ref=receipt["plan_ref"])
    prices()
    _, r = row()
    assert r["execution_evidence"] == "broker_confirmed" and r["user_net"] == pytest.approx(38.85)


def test_empty_scorecard_does_not_create_a_ledger_or_market_db(monkeypatch, tmp_path):
    from openinvest.core import memory_store

    root = tmp_path / "uninitialized"
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", root / "memory")
    monkeypatch.setattr(market_store, "DB_PATH", str(root / "db/market_data.db"))
    monkeypatch.setattr(trades_db, "DB_PATH", str(root / "db/trades.db"))
    board = user_alpha.user_alpha_scorecard()
    assert board["count"] == 0 and not root.exists()
    assert all(c["paired_count"] == 0 and c["mean_user_minus_system_pct"] is None for c in board["cohorts"].values())


def test_mixed_broker_and_self_reported_fills_require_reconciliation(book):
    root, receipt, _, _ = book
    report(book)
    client = dict(action="buy", symbol="AAPL", units=1, price=104, currency="USD",
                  ts="2026-11-16T19:05:00+00:00", source="mcp", fee=1, fee_status="reported")
    (root / "portfolio_history.jsonl").write_text(json.dumps(fill("live")) + "\n" + json.dumps(client) + "\n")
    ledger.record_execution(DID, True, plan_ref=receipt["plan_ref"], trade_ids=["history:0", "history:1"])
    assert row()[1]["execution_evidence"] == "ambiguous"
    prices()
    board, r = row()
    assert r["execution_evidence"] == "ambiguous" and r["user_net"] is None
    assert board["cohorts"]["broker_confirmed"]["paired_count"] == 0


def test_late_broker_fee_receipt_completes_window_without_mutating_the_fill(book):
    from openinvest.core.decision_evidence import _write_once
    from openinvest.core.evidence_eligibility import digest

    root, _, _, _ = book
    report(book)
    t = fill("live", fee_status="unknown")
    ref = t["source_reference"]
    ref.update(commission=None, commission_currency=None)
    (root / "portfolio_history.jsonl").write_text(json.dumps(t) + "\n")
    ledger.record_execution(DID, True, trade_ids=["history:0"])
    prices()
    assert row()[1]["user_net"] is None
    report_data = dict(account="test", execution_domain="broker_live", exec_id="42", broker="ibkr",
                       reported_commission=.75, currency="USD", fee_status="reported")
    key = digest(report_data)
    _write_once(root / ".evidence/broker_fee_reports" / f"{key}.json", {
        "report": report_data, "report_hash": key, "symbol": "AAPL", "captured_at": Clock.moment.isoformat(),
        "cash_applied": False, "purpose": "broker_commission_report_not_cash_application",
        "fill_source_reference": {**ref, "commission": .75, "commission_currency": "USD"},
    })
    assert row()[1]["user_net"] == pytest.approx(48.65)


def test_normal_price_ingestion_provides_completed_native_closes(book, monkeypatch):
    from types import SimpleNamespace

    report(book)
    ledger.record_execution(DID, False)
    days = pd.to_datetime(["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]).tz_localize("America/New_York")
    values = [99, 100, 100, 102, 102, 103, 110, 108]
    frame = pd.DataFrame({**{key: values for key in ("Open", "High", "Low", "Adj Close", "Close")},
                          "Volume": 1000, "Dividends": 0, "Stock Splits": 0}, index=days)
    regular = datetime(2026, 11, 19, 21, tzinfo=UTC)
    meta = {"symbol": "AAPL", "currency": "USD", "instrumentType": "EQUITY", "exchangeTimezoneName": "America/New_York",
            "currentTradingPeriod": {"regular": {"start": regular.replace(hour=14, minute=30).timestamp(),
                                                 "end": regular.timestamp()}}}
    monkeypatch.setattr(exchange_fee.yf, "Ticker", lambda symbol: SimpleNamespace(
        history=lambda **params: frame, history_metadata=meta))
    exchange_fee.get_history_data("AAPL")
    Clock.moment = datetime.now(UTC) + timedelta(seconds=1)
    assert row()[1]["user_net"] == pytest.approx(44.5)


@pytest.mark.parametrize("issue", ["future_end", "split_basis", "day_only_future"])
def test_incomplete_close_or_revised_share_basis_never_scores(book, issue):
    _, _, _, store = book
    report(book)
    ledger.record_execution(DID, False)
    prices()
    with store.conn:
        if issue == "future_end":
            store.conn.execute("UPDATE completed_native_closes SET end_at='2026-11-25T21:00:00Z' WHERE day='2026-11-17'")
        elif issue == "split_basis":
            store.conn.execute("UPDATE completed_native_closes SET close=55, previous_close=51.5 WHERE day='2026-11-17'")
        else:
            store.conn.execute("UPDATE completed_native_closes SET end_at=NULL, received_at='2026-11-17T15:00:00Z' WHERE day='2026-11-17'")
    board, r = row()
    assert r["status"] == "unavailable" and r["user_net"] is r["system_net"] is r["hold_net"] is None
    assert board["cohorts"]["self_reported"]["paired_count"] == 0


def test_system_cannot_acquire_at_a_known_pre_registration_close(book):
    _, _, _, store = book
    report(book)
    ledger.record_execution(DID, False)
    prices()
    with store.conn:
        store.conn.execute("UPDATE completed_native_closes SET close=105 WHERE day='2026-11-11'")
        store.conn.execute("UPDATE completed_native_closes SET previous_close=105 WHERE day='2026-11-12'")
    board, r = row()
    assert r["entry_day"] == "2026-11-11" and r["entry_reference_price"] == 105
    assert r["status"] == "unavailable" and r["system_net"] is r["user_minus_system"] is None
    assert r["hold_net"] == r["user_net"] == pytest.approx(19.5)
    assert board["cohorts"]["self_reported"]["paired_count"] == 0


def reported_fill(**changes):
    return dict({"side": "buy", "units": 1, "price": 104, "currency": "USD", "fee": .75,
                 "executed_at": "2026-11-16T19:00:00+00:00"}, **changes)


def test_explicit_user_fills_score_without_a_broker_or_a_portfolio_write(book):
    root, receipt, _, _ = book
    report(book)
    prices()
    one = reported_fill()
    kwargs = dict(plan_ref=receipt["plan_ref"], fill_status="partial", reported_fills=[one], idempotency_key="actual")
    first = ledger.record_execution(DID, True, **kwargs)
    assert ledger.record_execution(DID, True, **kwargs) == first
    board, r = row()
    assert first["execution_evidence"] == r["execution_evidence"] == "self_reported"
    assert r["status"] == "scored" and r["user_net"] == pytest.approx(48.65)
    assert board["cohorts"]["broker_confirmed"]["paired_count"] == 0
    assert not (root / "portfolio_history.jsonl").exists() and not (root / "portfolio.md").exists()
    sell = reported_fill(side="sell", units=6, price=108, fee=0, executed_at="2026-11-16T20:01:00+00:00")
    ledger.record_execution(DID, True, reported_fills=[one, sell], plan_ref=receipt["plan_ref"])
    assert row()[1]["user_net"] == pytest.approx(43.25)
    # A complete revision can correct a charge to a genuine reported zero.
    ledger.record_execution(DID, True, reported_fills=[reported_fill(fee=0)], plan_ref=receipt["plan_ref"])
    assert row()[1]["user_net"] == pytest.approx(49.4)


@pytest.mark.parametrize("kwargs", [
    {"reported_fills": []}, {"reported_fills": [reported_fill()], "trade_ids": ["history:0"]},
    {"reported_fills": [reported_fill()], "execution_domain": "broker_live"},
    {"reported_fills": [reported_fill()], "execution_domain": "paper_simulation"},
    {"reported_fills": [reported_fill(executed_at="2026-11-10T20:00:00Z")]},
    {"reported_fills": [reported_fill(executed_at="2026-12-30T12:00:00Z")]},
    {"reported_fills": [reported_fill(executed_at="2026-11-16T14:00:00")]},
    {"reported_fills": [reported_fill(fee=None)]},
])
def test_user_fills_cannot_backdate_a_plan_or_upgrade_execution_evidence(book, kwargs):
    root, receipt, _, _ = book
    report(book)
    prices()
    with pytest.raises(ValueError):
        ledger.record_execution(DID, True, plan_ref=receipt["plan_ref"], **kwargs)
    assert len((root / ".dreams/executions.jsonl").read_text().splitlines()) == 1


def test_user_fill_and_linked_broker_fill_are_not_added_together(book):
    root, receipt, _, _ = book
    report(book)
    prices()
    ledger.record_execution(DID, True, reported_fills=[reported_fill()], plan_ref=receipt["plan_ref"])
    t = fill("live", verdict_id=DID)
    (root / "portfolio_history.jsonl").write_text(json.dumps(t) + "\n")
    assert row()[1]["execution_evidence"] == "ambiguous" and row()[1]["user_net"] is None
    # An explicit broker-linked revision supersedes the user's earlier declaration.
    ledger.record_execution(DID, True, trade_ids=["history:0"], plan_ref=receipt["plan_ref"])
    assert row()[1]["execution_evidence"] == "broker_confirmed"
    assert row()[1]["user_net"] == pytest.approx(48.65)
