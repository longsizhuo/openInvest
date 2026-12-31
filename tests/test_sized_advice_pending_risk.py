"""A risk that is durable before dispatch can make older advice stale."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core.decision_evidence import (
    _pending_risk_status, current_decision, prepare_context, record_decision, seal_decision_transcript,
)
from openinvest.core.evidence_eligibility import digest
from openinvest.core.memory_store import MemoryStore
from openinvest.core.runner.event_format import EventBrief
from openinvest.db.event_store import EventStore
from openinvest.jobs.notification_delivery import reconcile_decisions
from openinvest.services.agent_queue import pending_committee_items
from openinvest.services.notification_outbox import NotificationOutbox
from tests.integrity_helpers import approve_event_reporting


SYMBOL = "BOT-CNY-GOLD"


def _record_action(store, context, monkeypatch, *, direction="BUY", direction_only=False):
    final = {
        "verdict": direction,
        "alloc_cny": 100 if direction == "BUY" else -100,
        "decision_status": "READY",
        "reasoning_review": {"status": "passed"},
    }
    if direction_only:
        final.update(
            alloc_cny=0, decision_status="REVIEW_REQUIRED",
            account_execution_unverified=True, qualification_reason="account_execution_only",
            holder_direction={"basis": "market_only_for_holder"},
            holder_direction_display={"schema": "openinvest.holder_direction.v1", "scope": "confirmed_holder",
                "direction": direction, "support": "Qualified evidence for direction",
                "counterevidence": "Qualified contrary evidence", "context_id": context["context_id"],
                "trade_authorized": False, "market_valid_until": (
                    datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
        )
    with monkeypatch.context() as patch:
        # The fixture's isolated directory simulates a prospective delivery.
        patch.setenv("INVEST_TEST_ISOLATED", "0")
        evidence = record_decision(store.root, SYMBOL, {"cio_memo": "synthetic supported rationale"},
                                   final, {}, context_id=context["context_id"], defer_generation=True)
    seal_decision_transcript(store.root, evidence, "sealed synthetic decision", publish=True)
    return evidence


def _publish_risk(store):
    index = EventStore(str(store.data_root / "db/events.db"))
    instant = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    index.upsert_event({
        "event_id": "new-risk", "event_type": "macro_data", "stance": "risk", "severity": "high",
        "affected_symbols": [SYMBOL], "one_line_claim": "Synthetic qualified downside", "ts": instant,
    })
    index.add_source("new-risk", src_name="synthetic", url="https://example.invalid/risk",
                     title="Synthetic downside release", snippet="Synthetic verified release",
                     raw_text="Synthetic verified release", published_at=instant, fetched_at=instant)
    approve_event_reporting(index, "new-risk")
    event = index.get_event_with_sources("new-risk")
    index.conn.close()
    return event


@pytest.fixture
def published_risk(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    return store, NotificationOutbox(store), _publish_risk(store)


def _enqueue_risk(box, event, *, symbol=SYMBOL, deadline=None, now=None):
    followup = {"symbols": [symbol], "event_ids": ["new-risk"]}
    if deadline is not None:
        followup["valid_until"] = deadline
    return box.enqueue("risk", {"subject": "Synthetic current risk", "plain": "risk evidence", "html": "risk evidence",
                               "discord": "risk evidence", "events": [event], "account_snapshot_included": False,
                               "followup": followup},
                       category="market_risk", policy="decision", now=now)


def test_qualified_risk_pending_handoff_blocks_delayed_sized_advice(published_risk, monkeypatch):
    store, box, event = published_risk
    context = prepare_context(store.root, SYMBOL, {"market_data": "prior market"})
    evidence = _record_action(store, context, monkeypatch)
    assert reconcile_decisions(store, box, now=datetime.now(timezone.utc)) == 1
    risk = _enqueue_risk(box, event)
    assert pending_committee_items(memory_root=store.root) == []
    assert _pending_risk_status(store.root, SYMBOL, context) == "qualified_unaddressed"
    assert not current_decision(store.root, evidence, SYMBOL)
    with box.connection() as db:
        old_notice = db.execute("SELECT id FROM notifications WHERE category='committee_result'").fetchone()[0]
        # A risk that cannot be handed off yet is still known.
        db.execute("UPDATE followups SET next_eligible_at=?, defer_reason='cost_budget' WHERE notification_id=?",
                   ((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp(), risk))
    sent = []
    box.flush(only_id=old_notice, sender=lambda channel, payload: sent.append(payload) or True)
    assert sent == [] and not box.receipt(old_notice)["accepted"]
    box.flush(only_id=risk, sender=lambda channel, payload: sent.append(payload) or True)
    assert sent and all("decision_direction" not in item for item in sent)


@pytest.mark.parametrize(("direction", "remains_current"), [("BUY", False), ("ACCUMULATE", False), ("TRIM", True)])
def test_direction_only_addition_rechecks_new_qualified_risk_before_dispatch(
        published_risk, monkeypatch, direction, remains_current):
    store, box, event = published_risk
    context = prepare_context(store.root, SYMBOL, {"market_data": "prior market"})
    decision = _record_action(store, context, monkeypatch, direction=direction, direction_only=True)
    assert current_decision(store.root, decision, SYMBOL, purpose="display")
    _enqueue_risk(box, event)
    assert pending_committee_items(memory_root=store.root) == []
    assert _pending_risk_status(store.root, SYMBOL, context) == "qualified_unaddressed"
    assert current_decision(store.root, decision, SYMBOL, purpose="display") == remains_current


@pytest.mark.parametrize("variant", ["covered", "wrong_symbol", "unbound_claim", "unbound_version", "expired", "quality_only"])
def test_only_current_uncovered_routed_risk_blocks_sized_advice(published_risk, monkeypatch, variant):
    store, box, event = published_risk
    selected = dict(event)
    if variant == "covered":
        inputs = {"event_brief": EventBrief("Synthetic verified risk", {"new-risk": event["_version_id"]})}
    else:
        inputs = {}
    context = prepare_context(store.root, SYMBOL, inputs)
    evidence = _record_action(store, context, monkeypatch)
    if variant == "quality_only":
        box.enqueue("error", {"decision_quality": True, "plain": "Provider unavailable"},
                    category="decision_quality", policy="decision")
    else:
        if variant == "unbound_claim":
            selected["one_line_claim"] = "different unverified claim"
        elif variant == "unbound_version":
            selected["_version_id"] += 1
        _enqueue_risk(box, selected, symbol="OTHER" if variant == "wrong_symbol" else SYMBOL,
                      deadline=0 if variant == "expired" else None)
    assert _pending_risk_status(store.root, SYMBOL, context) == "clear"
    assert current_decision(store.root, evidence, SYMBOL)


@pytest.mark.parametrize("covered", [False, True])
@pytest.mark.usefixtures("native_bank_session_clock")
def test_pending_exact_generated_risk_plan_respects_context_coverage(tmp_path, monkeypatch, covered):
    from openinvest.services.review_plans import observe_native_bank_quote, plan_brief, update_plan
    from tests.test_evidence_eligibility import approve
    from tests.test_review_plans_quality import _bank_quote

    store = MemoryStore(tmp_path / "memory")
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    spec = {"conditions": [{"metric": "bank_bid", "op": "<=", "unit": "CNY/g", "value": 365}],
            "expires_at": (now + timedelta(days=1)).isoformat()}
    plan_context = prepare_context(store.root, SYMBOL, {})
    parent = record_decision(store.root, SYMBOL, {},
                             {"verdict": "HOLD", "reasoning_review": {"status": "passed"}, "risk_review_plan": spec},
                             {}, context_id=plan_context["context_id"], defer_generation=True)
    quote = _bank_quote(now, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    inputs = {}
    if not covered:
        context = prepare_context(store.root, SYMBOL, inputs)
        evidence = _record_action(store, context, monkeypatch, direction="TRIM")
    saved = update_plan(store, SYMBOL, spec, now=now - timedelta(minutes=1), purpose="risk", evidence_id=parent["decision_id"])
    result = observe_native_bank_quote(store, SYMBOL, quote, now=now)
    assert result["state"] == "triggered" and result["plan_id"] == saved["plan_id"] and result["notification_id"]
    if covered:
        brief = plan_brief(store, SYMBOL, purpose="risk")
        inputs.update(portfolio_summary=brief, source_plan_refs=brief.plan_refs,
                      source_plan_bindings=brief.plan_bindings)
        context = prepare_context(store.root, SYMBOL, inputs)
        evidence = _record_action(store, context, monkeypatch, direction="TRIM")
    assert not pending_committee_items(memory_root=store.root)
    assert _pending_risk_status(store.root, SYMBOL, context) == ("clear" if covered else "qualified_unaddressed")
    assert current_decision(store.root, evidence, SYMBOL) == covered


def test_scoped_pending_risk_with_unavailable_index_is_not_a_verified_event(published_risk, monkeypatch):
    store, box, event = published_risk
    context = prepare_context(store.root, SYMBOL, {})
    evidence = _record_action(store, context, monkeypatch)
    _enqueue_risk(box, event)
    (store.data_root / "db/events.db").unlink()
    assert _pending_risk_status(store.root, SYMBOL, context) == "unavailable"
    assert not current_decision(store.root, evidence, SYMBOL)
