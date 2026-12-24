"""Pending native bank-cost review stays private and needs no manually configured price line."""
import json

import pytest

from openinvest.core.config import set_config_override
from openinvest.jobs import price_sentinel
from openinvest.services.notification_outbox import NotificationOutbox
from tests.test_native_bank_user_alerts import SYMBOL, bank_alerts


def _setup(bank_alerts, monkeypatch):
    store, clock, posting = bank_alerts
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL}]}, "")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", store.data_root)
    monkeypatch.setattr("openinvest.jobs.event_watch._load_user_context",
                        lambda: {"holdings": [], "watching": [SYMBOL]})
    set_config_override({"event": {"enabled": True, "email_mode": "daily_and_signals"}})
    return store, clock, posting


def _private_notices(store):
    with NotificationOutbox(store).connection() as db:
        return [dict(row) for row in db.execute("SELECT * FROM notifications WHERE category='bank_entry_cost_review' ORDER BY created,id")]


def test_native_cost_breach_queues_only_a_private_once_per_episode_review(bank_alerts, monkeypatch):
    store, _, posting = _setup(bank_alerts, monkeypatch)
    posting(697, 702)
    price_sentinel.run()
    assert _private_notices(store) == []
    posting(697, 701)
    price_sentinel.run(dry_run=True)
    assert _private_notices(store) == []
    price_sentinel.run()
    rows = _private_notices(store)
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert "701.5" not in rows[0]["payload"] and rows[0]["policy"] == "internal"
    assert payload["followup"]["event_ids"] == [] and payload["followup"]["symbols"] == [SYMBOL]
    assert not (store.data_root / "db/events.db").exists()
    price_sentinel.run()
    posting(696, 700)
    price_sentinel.run()
    assert len(_private_notices(store)) == 1
    posting(696, 701.5)
    price_sentinel.run()
    posting(695, 700.5)
    price_sentinel.run()
    assert len(_private_notices(store)) == 2


def test_private_cost_followup_dispatch_and_posting_revocation(bank_alerts, monkeypatch):
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.services.agent_queue import bind_context_requests, pending_committee_items
    from openinvest.services.analysis_dispatch import dispatch_followups

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    monkeypatch.setattr("openinvest.services.agent_queue._now", lambda: clock[0])
    calls = []
    monkeypatch.setattr("openinvest.services.event_trigger._trigger_committee",
                        lambda **request: calls.append(request) or "isolated-task")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    revoked = posting(699, 701)
    price_sentinel.run()
    row, = _private_notices(store)
    outbox = NotificationOutbox(store)
    result, = dispatch_followups(outbox, now=clock[0], only_id=row["id"])
    assert result["analysis_status"] == "queued"
    assert len(calls) == 1 and calls[0]["symbols"] == [SYMBOL] and calls[0]["event_ids"] == []
    assert all(c["status"] == "disabled" for c in outbox.receipt(row["id"])["channels"].values())
    saved, = bind_context_requests(store.root, SYMBOL, "", clock[0].isoformat())
    assert saved["bank_cost_review"] and saved["source_notification_id"] == row["id"]
    assert calls[0]["source_request_id"] == saved["request_id"]
    assert dispatch_followups(outbox, now=clock[0], only_id=row["id"]) == []

    Eligibility(store.data_root).revoke(revoked, "withdraw this test capture")
    assert pending_committee_items(now=clock[0], memory_root=store.root) == []
    posting(698, 700)
    price_sentinel.run()
    assert len(_private_notices(store)) == 1


@pytest.mark.parametrize("daily_cap", [1, 2])
def test_new_cost_crossing_uses_revision_without_bypassing_daily_budget(bank_alerts, monkeypatch, daily_cap):
    from datetime import timedelta

    from openinvest.services.analysis_dispatch import dispatch_followups
    from openinvest.services.event_trigger import reserve_analysis

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    set_config_override({"event": {"enabled": True, "committee_cooldown_hours": 12,
                                   "committee_daily_cap": daily_cap}})
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    monkeypatch.setattr("openinvest.services.agent_queue._now", lambda: clock[0])
    assert reserve_analysis(store, [(SYMBOL, 2)], now=clock[0] - timedelta(hours=8)) == [SYMBOL]
    posting(699, 700.50)
    price_sentinel.run()
    row, = _private_notices(store)
    box = NotificationOutbox(store)
    result, = dispatch_followups(box, now=clock[0], only_id=row["id"])
    if daily_cap == 1:
        assert result["analysis_status"] == "deferred"
        with box.connection() as db:
            followup = db.execute("SELECT defer_reason,submitted FROM followups WHERE notification_id=?", (row["id"],)).fetchone()
        assert followup["defer_reason"] == "cost_budget" and json.loads(followup["submitted"]) == {}
    else:
        assert result["analysis_status"] == "queued"
        assert dispatch_followups(box, now=clock[0], only_id=row["id"]) == []


@pytest.mark.parametrize("interruption", [
    None, "cost_changed", "claim_conflict", "restart_before_claim", "target_removed_after_restart",
    "response_lost", "restart_after_submission",
])
def test_shared_cost_crossing_wakes_ordinary_review_once(bank_alerts, monkeypatch, interruption):
    from datetime import timedelta

    from openinvest.services import analysis_dispatch, bank_cost_opportunity, event_trigger
    from openinvest.services.analysis_dispatch import dispatch_followups

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL, "alerts": {"price_above": 697}}]}, "")
    set_config_override({"event": {"enabled": True, "email_mode": "daily_and_signals", "min_severity": "low",
                                   "committee_cooldown_hours": 12, "committee_daily_cap": 3}})
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    monkeypatch.setattr("openinvest.services.agent_queue._now", lambda: clock[0])
    earlier = clock[0] - timedelta(hours=8)
    assert event_trigger.reserve_analysis(store, [(SYMBOL, 2)], now=earlier) == [SYMBOL]
    posting(699, 701)
    with monkeypatch.context() as before_crossing:
        before_crossing.setattr(bank_cost_opportunity, "observe_bank_cost", lambda *args, **kwargs: None)
        price_sentinel.run(dry_run=False)
    box = NotificationOutbox(store)
    with box.connection() as db:
        source, = db.execute("SELECT id,payload FROM notifications WHERE category='market_opportunity'")
    original = dispatch_followups(box, now=clock[0], only_id=source["id"])
    assert original[0]["analysis_status"] == "deferred"
    assert dispatch_followups(box, now=clock[0], only_id=source["id"]) == []

    price_sentinel.run(dry_run=False)
    assert not _private_notices(store)
    assert store.state_get(bank_cost_opportunity.STATE)["shared_review_id"] == source["id"]

    def change_basis():
        account = store.read("portfolio").metadata
        account["holdings"][0]["avg_cost"] = 700
        store.write("portfolio", "portfolio", account, "")

    original_reserve = event_trigger.reserve_analysis

    def interrupt_after_reservation(*args, **kwargs):
        result = original_reserve(*args, **kwargs)
        assert result == [SYMBOL]
        if interruption in ("restart_before_claim", "target_removed_after_restart"):
            raise RuntimeError("simulated interruption before claiming the cause")
        change_basis()
        return result

    with monkeypatch.context() as after_reservation:
        if interruption in ("cost_changed", "restart_before_claim", "target_removed_after_restart"):
            after_reservation.setattr(event_trigger, "reserve_analysis", interrupt_after_reservation)
        if interruption == "claim_conflict":
            after_reservation.setattr(analysis_dispatch, "_begin_dispatch", lambda *args: False)
        if interruption in ("response_lost", "restart_after_submission"):
            after_reservation.setenv("INVEST_REASONING_BY", "backend")

            def lose_response(**request):
                if interruption == "restart_after_submission":
                    raise SystemExit("simulated restart after submission")

            after_reservation.setattr(event_trigger, "_trigger_committee", lose_response)
        if interruption in ("restart_before_claim", "target_removed_after_restart"):
            with pytest.raises(RuntimeError, match="simulated interruption"):
                dispatch_followups(box, now=clock[0], only_id=source["id"])
        elif interruption == "restart_after_submission":
            with pytest.raises(SystemExit, match="simulated restart"):
                dispatch_followups(box, now=clock[0], only_id=source["id"])
        else:
            resumed, = dispatch_followups(box, now=clock[0], only_id=source["id"])

    if interruption in ("response_lost", "restart_after_submission", "target_removed_after_restart"):
        if interruption != "response_lost":
            clock[0] += timedelta(minutes=6)
            if interruption == "target_removed_after_restart":
                store.write("strategy", "strategy", {"target_assets": []}, "")
            dispatch_followups(box, now=clock[0], only_id=source["id"])
        with box.connection() as db:
            result = db.execute("SELECT status,reserved FROM followups WHERE notification_id=?", (source["id"],)).fetchone()
        if interruption == "target_removed_after_restart":
            assert result["status"] == "cancelled"
            assert not store.state_get("event_committee_triggers")["requests"]
        else:
            assert result["status"] == "unknown" and json.loads(result["reserved"]) == [SYMBOL]
            from openinvest.services.agent_queue import pending_committee_items

            request, = pending_committee_items(now=clock[0], memory_root=store.root)
            assert request["symbol"] == SYMBOL
        return

    if interruption:
        if interruption in ("claim_conflict", "restart_before_claim"):
            change_basis()
        if interruption == "restart_before_claim":
            clock[0] += timedelta(minutes=6)
        fallback, = dispatch_followups(box, now=clock[0], only_id=source["id"])
        assert fallback["analysis_status"] == "deferred"
        with box.connection() as db:
            lease = db.execute("SELECT status,task_id FROM analysis_causes WHERE notification_id=?", (source["id"],)).fetchone()
            retry = db.execute("SELECT defer_reason,reserved FROM followups WHERE notification_id=?", (source["id"],)).fetchone()
        assert lease["status"] == "preparing" and lease["task_id"] is None
        assert retry["defer_reason"] == "cooldown" and json.loads(retry["reserved"]) == []
        clock[0] = earlier + timedelta(hours=12, minutes=1)
        resumed, = dispatch_followups(box, now=clock[0], only_id=source["id"])
    assert resumed["analysis_status"] == "queued"
    assert dispatch_followups(box, now=clock[0], only_id=source["id"]) == []
    with box.connection() as db:
        rows = db.execute("SELECT id,payload FROM notifications").fetchall()
    assert [tuple(row) for row in rows] == [tuple(source)]


def test_unknown_basis_cannot_be_inferred_from_observed_sides(bank_alerts, monkeypatch):
    store, _, posting = _setup(bank_alerts, monkeypatch)
    monkeypatch.setattr("openinvest.services.analysis_targets.qualified_holdings", lambda _store: {})
    posting(690, 700)
    price_sentinel.run()
    assert _private_notices(store) == []


def test_recovery_above_cost_after_prepare_invalidates_bound_readback(bank_alerts, monkeypatch):
    import pandas as pd

    from openinvest.core import decision_evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.agent_queue import bind_context_requests
    from openinvest.services.analysis_dispatch import dispatch_followups
    from openinvest.services.ledger_evidence import store_source_status
    from openinvest.services.position_facts import build_position_facts
    from openinvest.services.review_plans import load_approved_native_bank_quote

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    monkeypatch.setattr("openinvest.services.agent_queue._now", lambda: clock[0])
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: clock[0])
    posting(699, 701)
    price_sentinel.run()
    box = NotificationOutbox(store)
    queued, = dispatch_followups(box, now=clock[0])
    assert queued["analysis_status"] == "queued"
    quote = load_approved_native_bank_quote(store, SYMBOL, now=clock[0])
    market = {"price": 700, "currency": "CNY", "unit": "g", "status": "qualified",
              "scope": "market_snapshot_not_position_quote", "freshness": "observed_quote",
              "price_basis": "native_bank_bid_ask_midpoint", "asof": quote["observed_at"],
              "source_ref": "market_reference:" + digest(quote), "is_fresh": True}
    frame = pd.DataFrame({"Close": [700.0]}, index=pd.to_datetime(["2026-11-30"]))
    frame.attrs.update(native_bank_quote=quote, native_bank_market_reference=market)
    ledger = store_source_status(store)
    holding, = store.read("portfolio").metadata["holdings"]
    position = build_position_facts(SYMBOL, holding=holding, ledger_evidence=ledger, frame=frame)
    assert position["bank_entry_cost"]["pre_fee_relation"] == "below"
    assert position["bank_entry_cost"]["extra_fees"] == "unknown"
    requests = bind_context_requests(store.root, SYMBOL, "", clock[0].isoformat())
    ctx = decision_evidence.prepare_context(store.root, SYMBOL, {"trigger_requests": requests,
        "position_facts": position, "market_reference": market, "native_bank_quote": quote})
    assert decision_evidence.load_context(store.root, ctx["context_id"], SYMBOL)["inputs"]["trigger_requests"] == requests

    posting(699, 702)
    price_sentinel.run()
    with pytest.raises(ValueError, match="bound bank cost review no longer"):
        decision_evidence.load_context(store.root, ctx["context_id"], SYMBOL)


def test_same_below_episode_rebinds_only_if_its_first_window_expired_without_submission(bank_alerts, monkeypatch):
    from datetime import timedelta

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    posting(699, 701)
    price_sentinel.run()
    original, = _private_notices(store)
    clock[0] += timedelta(minutes=26)
    posting(698, 700)
    price_sentinel.run()
    now = _private_notices(store)
    assert len(now) == 2
    assert original["expires"] < clock[0].timestamp()
    assert max(row["expires"] for row in now) > clock[0].timestamp()
    price_sentinel.run()
    assert len(_private_notices(store)) == 2


def test_late_receipt_of_older_posting_does_not_rearm_after_recovery(bank_alerts, monkeypatch):
    from datetime import timedelta
    from openinvest.core.evidence_eligibility import digest
    from tests.test_evidence_eligibility import approve
    from tests.test_review_plans_quality import _bank_quote

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    posting(698, 700)
    price_sentinel.run()
    posting(699, 702)
    price_sentinel.run()
    now = clock[0] + timedelta(seconds=3)
    old = {**_bank_quote(clock[0]-timedelta(seconds=1), origin="live"),
           "received_at": now.isoformat(), "bid": 696, "ask": 700}
    clock[0] = now
    path = store.data_root / "integrity/native-bank-quote.json"
    path.write_text(json.dumps(old))
    approve(store.data_root, "native_bank_quote:"+digest(old), old)
    price_sentinel.run()
    assert len(_private_notices(store)) == 1


@pytest.mark.parametrize("prior_state", ["queued", "dispatching", "unknown"])
def test_never_repeats_an_expired_attempt_after_a_possible_submission(bank_alerts, monkeypatch, prior_state):
    from datetime import timedelta

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    posting(699, 701)
    price_sentinel.run()
    row, = _private_notices(store)
    with NotificationOutbox(store).connection() as db:
        db.execute("UPDATE followups SET status=? WHERE notification_id=?", (prior_state,row["id"]))
    clock[0] += timedelta(minutes=26)
    posting(698, 700)
    price_sentinel.run()
    assert len(_private_notices(store)) == 1


def test_withdrawn_never_submitted_quote_can_rebind_without_replaying_it(bank_alerts, monkeypatch):
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.services.bank_cost_opportunity import request_current

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    original_source = posting(699, 701)
    price_sentinel.run()
    original, = _private_notices(store)
    Eligibility(store.data_root).revoke(original_source, "withdraw an unsubmitted capture")
    assert not request_current(store, original["id"], now=clock[0])
    posting(698, 700)
    price_sentinel.run()
    first, second = _private_notices(store)
    assert first["id"] == original["id"] and first["id"] != second["id"]
    assert request_current(store, second["id"], now=clock[0])


def test_state_without_an_outbox_row_recovers_from_enqueue_failure(bank_alerts, monkeypatch):
    from datetime import timedelta

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    import sqlite3

    box = NotificationOutbox(store)
    with box.connection() as db:
        db.execute("CREATE TRIGGER reject_private_review BEFORE INSERT ON notifications "
                   "WHEN NEW.category='bank_entry_cost_review' "
                   "BEGIN SELECT RAISE(ABORT, 'private review unavailable'); END")
    posting(699, 701)
    with pytest.raises(sqlite3.IntegrityError, match="private review unavailable"):
        price_sentinel.run()
    assert _private_notices(store) == []
    assert store.state_get("bank_entry_cost_review") is not None
    with box.connection() as db:
        db.execute("DROP TRIGGER reject_private_review")
    clock[0] += timedelta(minutes=26)
    posting(698, 700)
    price_sentinel.run()
    row, = _private_notices(store)
    assert row["created"] >= clock[0].timestamp()


def test_durable_request_blocks_retry_even_when_old_outbox_has_no_task_marker(bank_alerts, monkeypatch):
    from datetime import timedelta
    from openinvest.services.agent_queue import enqueue_committee

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    monkeypatch.setattr("openinvest.services.agent_queue._now", lambda: clock[0])
    posting(699, 701)
    price_sentinel.run()
    original, = _private_notices(store)
    enqueue_committee([SYMBOL], [], memory_root=store.root, valid_until=original["expires"],
                      bank_cost_review=True, source_notification_id=original["id"])
    clock[0] += timedelta(minutes=26)
    posting(698, 700)
    price_sentinel.run()
    assert len(_private_notices(store)) == 1


def test_cancelled_shared_review_does_not_mask_a_submitted_private_fallback(bank_alerts, monkeypatch):
    from datetime import timedelta

    from openinvest.services.bank_cost_opportunity import observe_bank_cost
    from openinvest.services.review_plans import load_approved_native_bank_quote

    store, clock, posting = _setup(bank_alerts, monkeypatch)
    posting(699, 701)
    quote = load_approved_native_bank_quote(store, SYMBOL, now=clock[0])
    box = NotificationOutbox(store)
    shared = box.enqueue("synthetic-shared-review", {"followup": {"symbols": [SYMBOL], "event_ids": []}},
                         category="market_opportunity", policy="analysis_only", now=clock[0])
    assert observe_bank_cost(store, SYMBOL, quote, now=clock[0], same_quote_review=lambda *_: shared) is None
    with box.connection() as db:
        db.execute("UPDATE followups SET status='cancelled' WHERE notification_id=?", (shared,))
    private = observe_bank_cost(store, SYMBOL, quote, now=clock[0], same_quote_review=lambda *_: None)
    assert store.state_get("bank_entry_cost_review")["shared_review_id"] == shared
    with box.connection() as db:
        db.execute("UPDATE followups SET status='queued',task_id='existing-task' WHERE notification_id=?", (private,))

    clock[0] += timedelta(minutes=26)
    posting(698, 700)
    price_sentinel.run()
    assert [row["id"] for row in _private_notices(store)] == [private]
