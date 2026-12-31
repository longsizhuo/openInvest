"""Portfolio-aware review notices reuse the existing market observation and outbox."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from openinvest.core.config import set_config_override
from openinvest.jobs import price_sentinel as sentinel
from openinvest.services.notification_outbox import NotificationOutbox
from tests.test_price_observation_components import context, daily

REAL_QUEUE = sentinel._queue_event


def holding(symbol="SYNTHETIC"):
    return {"symbol": symbol, "units": 2.0, "avg_cost": 140.0, "unit_label": "share",
            "kind": "equity", "cost_currency": "USD", "proxy_kind": "direct"}


def grade():
    return {"cost_basis": "client_recorded", "current_quantity": "client_recorded",
            "valuation_unit_mapping": {"qualified": True}}


def ownership(state, monkeypatch, row, qualified=True):
    state.store.write("user", "user", {}, "")
    state.store.write("portfolio", "portfolio", {"holdings": [row], "cash": {"USD": 0}}, "")
    monkeypatch.setattr("openinvest.services.ledger_evidence.account_source_status", lambda pm: {
        "ledger_domain": "client_reported", "status": "client_recorded",
        "holdings": {row["symbol"]: grade() if qualified else {}}})


def observed_day(context, price, *, bound=True):
    daily(context, price)
    source = context.daily.attrs["source_observation"]
    source.update(provider_symbol="SYNTHETIC", latest_price_observed=bound, history_basis_qualified=True)


@pytest.mark.parametrize(("case", "expected"), [
    ("held", True), ("tracking_only", False), ("zero", False), ("unknown_quantity", False),
    ("unbound_bar", False),
])
def test_held_only_completed_rally_routes_one_review_notice_without_paid_followup(context, monkeypatch, case, expected):
    row = holding()
    if case == "tracking_only":
        row["is_tracking_only"] = True
    if case == "zero":
        row["units"] = 0.0
    ownership(context, monkeypatch, row, case != "unknown_quantity")
    set_config_override({"event": {"email_mode": "daily_and_signals"}})
    monkeypatch.setattr(sentinel, "_queue_event", REAL_QUEUE)
    observed_day(context, 100)
    sentinel.run(dry_run=False)
    context.now += timedelta(days=1)
    observed_day(context, 125, bound=case != "unbound_bar")
    sentinel.run(dry_run=False)
    sentinel.run(dry_run=False)
    with NotificationOutbox(context.store).connection() as db:
        rows = db.execute("SELECT category,payload FROM notifications").fetchall()
        assert len(rows) == 1
        assert db.execute("SELECT count(*) FROM followups").fetchone()[0] == 0
    event = json.loads(rows[0]["payload"])["events"][0]
    assert (rows[0]["category"] == "market_opportunity") is expected
    assert ("proactive_opportunity_review" in event["entities"]) is expected
    assert ("人工复核" in event["one_line_claim"]) is expected
    assert "holding_cost_review" not in event["entities"]  # A daily reference cannot certify cost.


@pytest.mark.parametrize(("mode", "minimum", "unit", "reference", "marked"), [
    ("daily_and_signals", "mid", "share", False, True),
    ("daily_and_signals", "low", "share", False, True),
    ("daily_and_risk", "low", "share", False, False),
    ("daily_and_signals", "low", "g", False, False),
    ("daily_and_signals", "low", "share", True, False),
])
def test_configured_cost_line_keeps_one_notice_and_requires_native_units(context, monkeypatch, mode, minimum, unit, reference, marked):
    set_config_override({"event": {"email_mode": mode, "min_severity": minimum}})
    row = holding()
    target = {"symbol": row["symbol"], "alerts": {"drawdown_from_cost_pct": 10.0},
              "holding": row, "cost_qualification": grade()}
    monkeypatch.setattr(sentinel, "_alert_targets", lambda **_: [target])
    monkeypatch.setattr(sentinel, "_queue_event", REAL_QUEUE)
    stamp = context.now.isoformat()
    quote = SimpleNamespace(symbol=row["symbol"], price=100, unit=unit, currency="USD",
             is_stale=False, is_reference=reference, observed_at=stamp, last_updated=stamp[:10],
             price_basis="raw_close", extra={}, source_observation={"provider_symbol": row["symbol"],
                 "quote_fresh": True, "quote_asof": stamp, "received_at": stamp})
    monkeypatch.setattr("openinvest.services.price_alerts.fetch_quote", lambda *a: quote)
    context.evaluate_user_lines(context.store, context.now, False)
    context.evaluate_user_lines(context.store, context.now, False)
    with NotificationOutbox(context.store).connection() as db:
        rows = db.execute("SELECT payload,category FROM notifications").fetchall()
        if reference or unit != "share":
            assert not rows
            return
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        event = payload["events"][0]
        assert ("holding_cost_review" in event["entities"]) is marked
        assert (rows[0]["category"] == "market_opportunity") is marked
        if marked:
            assert "净投入" in event["one_line_claim"] and "加仓会扩大风险" in event["one_line_claim"]
            if minimum == "low":
                assert payload["followup"]["symbols"] == [row["symbol"]]
            else:
                assert payload["followup"] is None
        else:
            assert rows[0]["category"] == "market_risk"


def test_rare_move_only_compares_qualified_native_price_to_book_cost():
    source = {"provider_symbol": "SYNTHETIC", "quote_fresh": True,
              "instrument_type": "EQUITY", "currency": "USD"}
    assert sentinel._below_native_cost("SYNTHETIC", 100, source, (holding(), grade()))
    for row, fields in (({**holding(), "unit_label": "克"}, grade()),
                        ({**holding(), "cost_currency": "CNY"}, grade()),
                        (holding(), {**grade(), "cost_basis": "unknown"})):
        assert not sentinel._below_native_cost("SYNTHETIC", 100, source, (row, fields))
    assert not sentinel._below_native_cost("SYNTHETIC", 150, source, (holding(), grade()))
    assert not sentinel._below_native_cost("SYNTHETIC", 100, {**source, "quote_fresh": False}, (holding(), grade()))


def test_existing_native_downside_hit_can_prompt_cost_review_without_an_explicit_price_line(context, monkeypatch):
    set_config_override({"event": {"email_mode": "daily_and_signals"}})
    ownership(context, monkeypatch, holding())
    now = context.now
    source = {"provider_symbol": "SYNTHETIC", "symbol": "SYNTHETIC", "quote_fresh": True,
              "received_at": now.isoformat(), "quote_asof": now.isoformat(), "fetch_status": "ok",
              "interval_completed": True, "price_basis": "raw_close", "currency": "USD",
              "instrument_type": "EQUITY"}
    intra = {"status": "observed", "price": 100., "closes": [120., 115., 100.], "atr_pct": 1.,
             "source_observation": source, "last_bar_utc": now, "session_date": now.date().isoformat()}
    monkeypatch.setattr(sentinel, "_fetch_frames", lambda sym: {"intraday": intra})
    monkeypatch.setattr("openinvest.services.review_plans.observe_quote", lambda *a, **k: {})
    monkeypatch.setattr(sentinel, "_queue_event", REAL_QUEUE)
    sentinel.run(dry_run=False)
    sentinel.run(dry_run=False)
    with NotificationOutbox(context.store).connection() as db:
        rows = db.execute("SELECT category,payload FROM notifications").fetchall()
        assert len(rows) == 1 and rows[0]["category"] == "market_risk"
        event = json.loads(rows[0]["payload"])["events"][0]
        assert event["stance"] == "risk"
        assert "holding_cost_review" in event["entities"] and "净投入" in event["one_line_claim"]
        assert db.execute("SELECT count(*) FROM followups").fetchone()[0] == 0
