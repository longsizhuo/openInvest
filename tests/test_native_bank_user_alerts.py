"""User lines use approved same-bank posting sides with private ledger context."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core.config import set_config_override
from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.memory_store import MemoryStore
from openinvest.db.event_store import EventStore
from openinvest.jobs import price_sentinel
from openinvest.services.notification_outbox import NotificationOutbox
from tests.test_evidence_eligibility import approve
from tests.test_native_bank_decision_input import SYMBOL, _tape, _write_tape
from tests.test_review_plans_quality import _bank_quote


@pytest.fixture
def bank_alerts(tmp_path, monkeypatch, native_bank_session_clock):
    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    monkeypatch.setattr("openinvest.services.price_alerts.fetch_quote", lambda *a, **k: pytest.fail("generic quote"))
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", lambda *a, **k: pytest.fail("generic history"))
    moment = native_bank_session_clock

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment[0]

    monkeypatch.setattr(price_sentinel, "datetime", Clock)
    set_config_override({"event": {"enabled": True, "min_severity": "low", "email_mode": "daily_and_signals"}})
    store.write("user", "user", {}, "Synthetic owner")
    store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "cash": {"CNY": 10000},
        "holdings": [{"symbol": SYMBOL, "native_instrument": SYMBOL, "yfinance_proxy": SYMBOL,
                      "kind": "metal", "proxy_kind": "direct", "unit_label": "克", "cost_currency": "CNY",
                      "avg_cost": 701.50, "units": 100}]}, "")

    def posting(bid, ask):
        moment[0] += timedelta(seconds=1)
        raw = {**_bank_quote(moment[0], origin="live"), "bid": bid, "ask": ask}
        path = store.data_root / "integrity/native-bank-quote.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(raw))
        key = "native_bank_quote:" + digest(raw)
        approve(store.data_root, key, raw)
        return key

    return store, moment, posting


def test_cost_alert_uses_bid_but_only_lower_ask_opens_cost_opportunity(bank_alerts):
    store, clock, posting = bank_alerts
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "alerts": {
        "drawdown_from_cost_pct": .4, "price_below": 700.5}}]}, "")
    posting(bid=698, ask=702)
    # The bid breaches, while the midpoint and ask would both have missed the configured drawdown.
    dry = price_sentinel._check_user_alerts(store, clock[0], dry_run=True)
    assert set(dry) == {f"{SYMBOL}:drawdown_from_cost_pct", f"{SYMBOL}:price_below"}
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()
    price_sentinel._check_user_alerts(store, clock[0], dry_run=False)
    posting(bid=698, ask=701)
    for _ in range(2):
        price_sentinel._check_user_alerts(store, clock[0], dry_run=False)
    with NotificationOutbox(store).connection() as db:
        payloads = [json.loads(row[0]) for row in db.execute("SELECT payload FROM notifications")]
    assert len(payloads) == 3  # Existing scalar line, cost risk, and later cost opportunity.
    events = [record["events"][0] for record in payloads]
    hits = [record for record in events if record["_market_witness"]["rule"] == "drawdown_from_cost_pct"]
    assert {e["stance"] for e in hits} == {"risk", "opportunity"}
    assert all("701.5" not in event["one_line_claim"] and "-0.50%" not in event["one_line_claim"] for event in hits)
    assert all(event["_market_witness"]["quote"]["bid"] == 698 for event in hits)
    assert [e["_market_witness"]["quote"]["ask"] for e in hits if "holding_cost_review" in e["entities"]] == [701]


def test_native_day_rule_never_uses_generic_market_and_rechecks_both_approvals(bank_alerts):
    store, clock, posting = bank_alerts
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "alerts": {"day_rise_pct": 1}}]}, "")
    quote_id = posting(bid=709, ask=711)
    without_history = price_sentinel._check_user_alerts(store, clock[0], dry_run=True)
    assert not without_history
    assert without_history.coverage[SYMBOL]["unavailable_rules"] == ["day_rise_pct"]
    tape_id = _write_tape(store, _tape(clock[0]))
    assert price_sentinel._check_user_alerts(store, clock[0], dry_run=False) == [f"{SYMBOL}:day_rise_pct"]
    with NotificationOutbox(store).connection() as db:
        payload = json.loads(db.execute("SELECT payload FROM notifications").fetchone()[0])
    event, = payload["events"]
    assert event["_market_witness"]["tape_id"] == tape_id
    index = EventStore(str(store.data_root / "db/events.db"))
    try:
        assert index.get_event(event["event_id"])
        Eligibility(store.data_root).revoke(tape_id, "withdrawn synthetic historical source")
        assert index.get_event(event["event_id"]) is None
        assert index.get_event(event["event_id"], purpose="audit")
        Eligibility(store.data_root).revoke(quote_id, "withdrawn synthetic native posting")
        missing = price_sentinel._check_user_alerts(store, clock[0], dry_run=True)
        assert missing.coverage[SYMBOL]["status"] == "native_bank_user_price_line_unavailable"
    finally:
        index.conn.close()


@pytest.mark.parametrize(('explicit_line', 'severity', 'pullback'), [
    (False, 'mid', True), (True, 'low', False), (True, 'mid', True),
])
def test_ordinary_bank_recovery_queues_analysis_and_deduplicates_user_lines(
        bank_alerts, monkeypatch, explicit_line, severity, pullback):
    from openinvest.core.runner.event_format import format_event_brief
    from openinvest.services.analysis_dispatch import dispatch_followups

    store, clock, posting = bank_alerts
    asset = {'symbol': SYMBOL, **({'alerts': {'price_above': 700}} if explicit_line else {})}
    store.write('strategy', 'strategy', {'target_assets': [asset]}, '')
    set_config_override({'event': {'enabled': True, 'min_severity': severity, 'email_mode': 'daily_and_signals'}})
    monkeypatch.setattr('openinvest.paths.INVEST_ROOT', store.data_root)
    monkeypatch.setattr('openinvest.jobs.event_watch._load_user_context',
                        lambda: {'holdings': [], 'watching': [SYMBOL]})
    tape = _tape(clock[0])
    tape['quotes'][-2].update(bid='699', ask='701')
    tape['quotes'][-1].update(bid='698.8', ask='700.8')
    tape_id = _write_tape(store, tape)
    posting(699, 701)
    dry = price_sentinel.run(dry_run=True)
    assert SYMBOL in dry['detected_symbols']
    assert not (store.data_root / 'db/notification_outbox.sqlite').exists()
    for _ in range(2):
        assert price_sentinel.run(dry_run=False)['coverage'][SYMBOL]['return_reference'] == 'insufficient_history'
    box = NotificationOutbox(store)
    with box.connection() as db:
        notices = db.execute('SELECT id,category,policy,payload FROM notifications').fetchall()
    recoveries = [(row, json.loads(row['payload'])) for row in notices
                  if json.loads(row['payload'])['events'][0]['_market_witness']['kind'] == 'native_bank_pullback']
    assert len(recoveries) == int(pullback)
    assert len(notices) == int(explicit_line) + int(pullback)
    if not pullback:
        return

    row, payload = recoveries[0]
    assert row['category'] == 'market_opportunity' and row['policy'] == 'analysis_only'
    event, = payload['events']
    assert payload['followup']['symbols'] == [SYMBOL]
    assert event['_market_witness']['prior_completed'][-1]['ask'] == '700.8'
    assert all(channel['status'] == 'disabled' for channel in box.receipt(row['id'])['channels'].values())
    index = EventStore(str(store.data_root / 'db/events.db'))
    try:
        captured = index.get_event(event['event_id'])
        assert captured['stance'] == 'opportunity'
        brief = format_event_brief([captured])
        assert '[neutral/mid]' in brief and event['event_id'] in brief.event_versions
        requested = []
        monkeypatch.setattr('openinvest.services.event_trigger._trigger_committee',
                            lambda **request: requested.append(request) or 'synthetic-task')
        dispatch_followups(box, now=clock[0] + timedelta(minutes=1), event_store=index)
        assert requested == [{'symbols': [SYMBOL], 'event_ids': [event['event_id']]}]

        posting(699.1, 701.1)
        price_sentinel.run(dry_run=False)
        with box.connection() as db:
            assert db.execute('SELECT count(*) FROM notifications').fetchone()[0] == len(notices)
        Eligibility(store.data_root).revoke(tape_id, 'synthetic history correction')
        assert index.get_event(event['event_id']) is None
        assert index.get_event(event['event_id'], purpose='audit') is not None
    finally:
        index.conn.close()


@pytest.mark.parametrize("ineligible", ["paper_ledger", "other_instrument", "zero_quantity"])
def test_bank_cost_signal_requires_a_qualified_same_product_position(bank_alerts, ineligible):
    store, clock, posting = bank_alerts
    portfolio = dict(store.read("portfolio").metadata)
    if ineligible == "paper_ledger":
        portfolio["ledger_domain"] = "paper_simulation"
    elif ineligible == "other_instrument":
        portfolio["holdings"][0]["native_instrument"] = "GC=F"
    else:
        portfolio["holdings"][0]["units"] = 0
    store.write("portfolio", "portfolio", portfolio, "")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "alerts": {
        "drawdown_from_cost_pct": .4, "price_below": 700.5}}]}, "")
    posting(bid=698, ask=701)
    result = price_sentinel._check_user_alerts(store, clock[0], dry_run=True)
    assert result == [f"{SYMBOL}:price_below"]
    assert result.coverage[SYMBOL]["unavailable_rules"] == ["drawdown_from_cost_pct"]


def test_status_and_sentinel_use_identical_bank_sides_without_valuing_the_account(bank_alerts, monkeypatch):
    from openinvest.services.skill_views import build_status_view

    store, clock, posting = bank_alerts
    monkeypatch.setattr("openinvest.utils.quotes.get_quote", lambda *a, **k: pytest.fail("generic account valuation"))
    monkeypatch.setattr("openinvest.services.account_performance.build_account_performance",
                        lambda *a, **k: pytest.fail("generic performance valuation"))
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "alerts": {
        "drawdown_from_cost_pct": .4, "price_below": 700.5, "day_rise_pct": .125}}]}, "")
    posting(bid=698, ask=702)
    _write_tape(store, _tape(clock[0]))

    hits = price_sentinel._check_user_alerts(store, clock[0], dry_run=True)
    status = build_status_view()
    holding, = status["all_holdings"]
    lines = {line["rule"]: line for line in holding["alerts"]}
    assert set(hits) == {f"{SYMBOL}:{name}" for name, line in lines.items() if line["breached"]}
    assert lines["price_below"]["current"] == 700
    assert lines["drawdown_from_cost_pct"]["current"] == pytest.approx(-0.4989)
    assert lines["day_rise_pct"]["current"] == 0
    assert holding["bank_alert_posting"]["bank_bid"] == 698
    assert holding["bank_alert_posting"]["bank_ask"] == 702
    assert holding["bank_alert_posting"]["scope"] == "public_posting_for_alerts"
    assert holding["avg_cost"] == 701.5 and holding["units"] == 100
    assert all(holding[k] is None for k in ("current_price", "market_value", "market_value_cny", "pnl", "pnl_pct"))
    assert holding["pnl_basis"] == holding["market_value_basis"] == "unknown"
    assert status["cash"]["cny"] == 10000 and status["total_assets_cny"] is None
    assert status["total_assets_excludes"] == [SYMBOL]
    assert status["tracking_projection"]["total_assets_cny"] is None
    assert status["performance"]["reason"] == "native_bank_position_mark_unavailable"


@pytest.mark.parametrize("tracking_row", [True, False])
def test_tracking_bank_posting_is_only_a_reference_for_configured_alerts(bank_alerts, monkeypatch, tracking_row):
    from openinvest.services.skill_views import build_status_view

    store, _, posting = bank_alerts
    monkeypatch.setattr("openinvest.utils.quotes.get_quote", lambda *a, **k: pytest.fail("generic reference"))
    portfolio = dict(store.read("portfolio").metadata)
    if tracking_row:
        portfolio["holdings"][0].update(units=0, avg_cost=0, is_tracking_only=True)
    else:
        portfolio["holdings"] = []
    store.write("portfolio", "portfolio", portfolio, "")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "alerts": {"price_below": 701}}]}, "")
    quote_id = posting(bid=698, ask=702)
    [holding] = build_status_view()["all_holdings"]
    assert holding["is_tracking_only"] and holding["current_price"] == 700
    assert holding["is_reference"] and holding["bank_alert_posting"]["is_reference"]
    assert holding["market_value"] is None and holding["pnl"] is None

    Eligibility(store.data_root).revoke(quote_id, "withdrawn synthetic posting")
    [unknown] = build_status_view()["all_holdings"]
    assert unknown["current_price"] is None and "bank_alert_posting" not in unknown
    assert unknown["alerts"][0]["current"] is None and not unknown["alerts"][0]["breached"]
