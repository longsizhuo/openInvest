"""A qualified decision can finish the plan it consumed before updating its own plan."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core.decision_evidence import (
    current_decision, load_context, prepare_context, record_decision, seal_decision_transcript,
)
from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.memory_store import MemoryStore
from openinvest.services.agent_queue import (
    acknowledge_context_decision, bind_context_requests, enqueue_committee, pending_committee_items,
)
from openinvest.services.notification_outbox import NotificationOutbox
from openinvest.services.review_plans import observe_native_bank_quote, plan_brief, update_plan
from tests.test_evidence_eligibility import approve
from tests.test_review_plans_quality import _bank_quote


SYMBOL = "BOT-CNY-GOLD"
pytestmark = pytest.mark.usefixtures("native_bank_session_clock")


def _seal_response(store, context, plan, *, publish=True):
    verdict = {
        "verdict": "HOLD", "decision_status": "READY",
        "reasoning_review": {"status": "passed"}, "review_plan": plan,
    }
    evidence = record_decision(store.root, SYMBOL, {}, verdict, {}, context_id=context["context_id"],
                               defer_generation=True)
    seal_decision_transcript(store.root, evidence, "Frozen synthetic response", publish=publish)
    return evidence


def _prepare_triggered_plan(store, *, newer_ask=None):
    now = datetime.now(timezone.utc) - timedelta(minutes=3)
    original = {
        "conditions": [{"metric": "bank_ask", "op": ">=", "value": 367.40, "unit": "CNY/g"}],
        "logic": "all", "expires_at": (now + timedelta(days=5)).isoformat(),
    }
    context = prepare_context(store.root, SYMBOL, {})
    first = _seal_response(store, context, original)
    saved = update_plan(store, SYMBOL, original, evidence_id=first["decision_id"], now=now - timedelta(minutes=2))
    quote = _bank_quote(now, origin="live")
    quote_id = "native_bank_quote:" + digest(quote)
    approve(store.data_root, quote_id, quote)
    triggered = observe_native_bank_quote(store, SYMBOL, quote, now=now)
    assert triggered["plan_id"] == saved["plan_id"] and triggered["state"] == "triggered"
    with NotificationOutbox(store).connection() as db:
        notice = json.loads(db.execute("SELECT payload FROM notifications").fetchone()[0])
    source = {key: notice[key] for key in ("plan_scope", "plan_symbol", "plan_causes", "plan_bindings")}
    request = enqueue_committee([SYMBOL], [], plan_source=source, memory_root=store.root)
    assert pending_committee_items(memory_root=store.root)[0]["request_ids"] == [request.split(":")[1]]
    brief = plan_brief(store, SYMBOL, purpose="review")
    bindings = bind_context_requests(store.root, SYMBOL, "", datetime.now(timezone.utc).isoformat(),
                                     source_plan_bindings=brief.plan_bindings)
    assert len(bindings) == 1 and bindings[0]["plan_source"] == source
    inputs = {
        "portfolio_summary": brief, "source_plan_refs": brief.plan_refs,
        "source_plan_bindings": brief.plan_bindings, "trigger_requests": bindings,
    }
    if newer_ask is not None:
        newer = _bank_quote(now + timedelta(minutes=1), origin="live")
        newer.update(bid=newer_ask - 5.0, ask=newer_ask)
        approve(store.data_root, "native_bank_quote:" + digest(newer), newer)
        inputs["native_bank_quote"] = newer
    context = prepare_context(store.root, SYMBOL, inputs)
    assert load_context(store.root, context["context_id"], SYMBOL)
    replacement = {
        **original, "replaces_plan_id": saved["plan_id"], "change_reason": "Reassess the new bank hurdle",
        "conditions": [{**original["conditions"][0], "value": 375}],
    }
    return context, replacement, quote_id


def test_decision_rechecks_its_own_plan_successor_and_completes_once(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, _ = _prepare_triggered_plan(store)
    evidence = _seal_response(store, context, replacement)
    assert current_decision(store.root, evidence, SYMBOL, purpose="completion", allow_pending_requests=True)

    successor = update_plan(store, SYMBOL, replacement, evidence_id=evidence["decision_id"])
    assert successor["state"] == "active" and successor["replaces_plan_id"] == replacement["replaces_plan_id"]
    with pytest.raises(ValueError, match="referenced_plan_changed_during_preparation"):
        load_context(store.root, context["context_id"], SYMBOL)
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 1
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 0
    assert current_decision(store.root, evidence, SYMBOL, purpose="display")


def test_own_successor_is_not_authority_to_reuse_a_revoked_trigger(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, quote_id = _prepare_triggered_plan(store)
    evidence = _seal_response(store, context, replacement)
    update_plan(store, SYMBOL, replacement, evidence_id=evidence["decision_id"])
    assert current_decision(store.root, evidence, SYMBOL, purpose="completion")
    Eligibility(store.data_root).revoke(quote_id, "synthetic trigger withdrawal")
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 0
    assert not current_decision(store.root, evidence, SYMBOL, purpose="display")


def test_different_decision_cannot_replace_own_successor_evidence(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, _ = _prepare_triggered_plan(store)
    evidence = _seal_response(store, context, replacement)
    foreign = _seal_response(store, context, replacement, publish=False)
    updated = update_plan(store, SYMBOL, replacement, evidence_id=foreign["decision_id"])
    assert updated["evidence_id"] == foreign["decision_id"]
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 0
    assert not current_decision(store.root, evidence, SYMBOL, purpose="display")


@pytest.mark.parametrize("change", ["same", "expires_later", "still_met"])
def test_bank_plan_cannot_rearm_an_already_satisfied_rule(tmp_path, change):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, _ = _prepare_triggered_plan(store)
    old = pending_committee_items(memory_root=store.root)[0]["requests"][0]["plan_source"]
    before = store.state_get("review_plan_" + SYMBOL)
    replacement["conditions"][0]["value"] = 366.00 if change == "still_met" else 367.40
    if change == "expires_later":
        replacement["expires_at"] = (
            datetime.fromisoformat(replacement["expires_at"]) + timedelta(days=1)
        ).isoformat()

    evidence = _seal_response(store, context, replacement)
    for _ in range(2):
        final = update_plan(store, SYMBOL, replacement, evidence_id=evidence["decision_id"])
        assert final["plan_id"] == before["plan_id"] and final["state"] == "triggered"
        assert final["trigger_observation"] == before["trigger_observation"]
        assert final["changed_at"] == before["changed_at"]
        assert final["last_error"] == "native_bank_replacement_condition_already_met"
    assert [item["kind"] for item in final["alerts"]] == ["conditions_met", "replacement_rejected"]
    assert pending_committee_items(memory_root=store.root)[0]["requests"][0]["plan_source"] == old
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 1


@pytest.mark.parametrize("newer_ask,result", [(366.00, "active"), (372.00, "triggered")])
def test_rearm_uses_only_the_newer_quote_in_the_exact_replacement(tmp_path, newer_ask, result):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, _ = _prepare_triggered_plan(store, newer_ask=newer_ask)
    replacement["conditions"][0]["value"] = 367.40
    evidence = _seal_response(store, context, replacement)
    final = update_plan(store, SYMBOL, replacement, evidence_id=evidence["decision_id"])
    assert final["state"] == result
    assert (final["plan_id"] != replacement["replaces_plan_id"]) == (result == "active")
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 1


def test_new_quote_cannot_be_borrowed_from_a_different_replacement_spec(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, _ = _prepare_triggered_plan(store, newer_ask=366.00)
    evidence = _seal_response(store, context, replacement)
    replacement["conditions"][0]["value"] = 367.40
    final = update_plan(store, SYMBOL, replacement, evidence_id=evidence["decision_id"])
    assert final["state"] == "triggered" and final["plan_id"] == replacement["replaces_plan_id"]
    assert final["last_error"] == "native_bank_replacement_condition_already_met"


def test_expired_untriggered_bank_plan_can_be_renewed(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    now = datetime.now(timezone.utc)
    original = {
        "conditions": [{"metric": "bank_bid", "op": "<=", "value": 362.00, "unit": "CNY/g"}],
        "expires_at": (now - timedelta(minutes=1)).isoformat(),
    }
    saved = update_plan(store, SYMBOL, original, now=now - timedelta(minutes=2))
    assert update_plan(store, SYMBOL, now=now)["state"] == "expired"
    renewal = {**original, "expires_at": (now + timedelta(days=1)).isoformat(),
               "replaces_plan_id": saved["plan_id"], "change_reason": "Renew an unmet observation"}
    final = update_plan(store, SYMBOL, renewal, now=now)
    assert final["state"] == "active" and final["replaces_plan_id"] == saved["plan_id"]


def test_frozen_trigger_time_cannot_change_without_new_context(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context, replacement, _ = _prepare_triggered_plan(store)
    evidence = _seal_response(store, context, replacement)
    record = store.state_get("review_plan_" + SYMBOL)
    shifted = datetime.fromisoformat(record["changed_at"]) + timedelta(seconds=30)
    store.state_set("review_plan_" + SYMBOL, {**record, "changed_at": shifted.isoformat()})

    with pytest.raises(ValueError, match="referenced_plan_trigger_unqualified"):
        load_context(store.root, context["context_id"], SYMBOL)
    assert acknowledge_context_decision(store.root, context["context_id"], evidence["decision_id"]) == 0


def test_preparation_cannot_freeze_a_different_plan_from_the_brief(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context, _, _ = _prepare_triggered_plan(store)
    inputs = context["inputs"]
    current = store.state_get("review_plan_" + SYMBOL)
    newer = _bank_quote(datetime.now(timezone.utc), origin="live")
    newer["ask"] += 1
    approve(store.data_root, "native_bank_quote:" + digest(newer), newer)
    updated_trigger = {"quote": newer, "evidence_mode": "live",
                       "midpoint_cny_per_gram": float((newer["bid"] + newer["ask"]) / 2)}
    store.state_set("review_plan_" + SYMBOL, {
        **current, "changed_at": newer["observed_at"], "trigger_observation": updated_trigger,
    })
    with pytest.raises(ValueError, match="rendered_plan_changed_during_preparation"):
        prepare_context(store.root, SYMBOL, inputs)
