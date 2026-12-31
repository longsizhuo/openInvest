"""Conditional cost guidance must still match the actual frozen ask and held cost."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core.decision_evidence import (
    advice_qualified, current_decision, enforce_input_health, prepare_context, record_decision, seal_decision_transcript,
)
from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.holder_direction import ENTRY_QUOTE_CONDITION, direction_projection, display_text
from openinvest.services.ledger_evidence import store_source_status
from openinvest.services.position_facts import BANK_ENTRY_COST_BASIS, SCHEMA, bank_entry_cost_from_posting
from tests.test_evidence_eligibility import approve
from tests.test_holder_direction_delivery import proposal
from tests.test_review_plans_quality import _bank_quote
from tests.test_sized_advice_pending_risk import _enqueue_risk, published_risk


SYMBOL = "BOT-CNY-GOLD"


@pytest.fixture(autouse=True)
def _use_native_session_for_cost_evidence(monkeypatch, native_bank_session_clock):
    monkeypatch.setattr("tests.test_sized_advice_pending_risk.datetime", datetime)


def _record_condition(store, *, fault=None, observed_ask=False, defense=False, reassessment=False):
    observation = datetime.now(timezone.utc) - timedelta(minutes=1)
    posting = _bank_quote(observation, origin="live")
    quote_id = "native_bank_quote:" + digest(posting)
    approve(store.data_root, quote_id, posting)
    market = {
        "price": 367.65, "currency": "CNY", "unit": "g", "status": "qualified",
        "scope": "market_snapshot_not_position_quote", "freshness": "observed_quote",
        "price_basis": "native_bank_bid_ask_midpoint", "asof": posting["observed_at"],
        "source_ref": "market_reference:" + digest(posting), "is_fresh": True,
    }
    fingerprint = store_source_status(store)["content_sha256"]
    ledger = {
        "status": "client_recorded", "ledger_domain": "client_reported", "content_sha256": fingerprint,
        "holdings": {SYMBOL: {"current_quantity": "client_recorded", "cost_basis": "client_recorded",
                              "valuation_unit_mapping": {"qualified": True}}},
    }
    source = f"ledger:{fingerprint}:holdings:{SYMBOL}"
    position = {
        "schema": SCHEMA, "symbol": SYMBOL, "ledger_domain": "client_reported",
        "quantity": {"status": "qualified", "value": 2, "unit": "g", "source_ref": source + ":current_quantity"},
        "cost": {"status": "qualified", "value": 380, "unit": "g", "currency": "CNY", "source_ref": source + ":cost_basis"},
        "quote": {"status": "unknown"},
    }
    position["bank_entry_cost"] = bank_entry_cost_from_posting(position, posting, market)
    assert position["bank_entry_cost"]["pre_fee_relation"] == "below"
    if fault == "invented_ask":
        position["bank_entry_cost"]["posted_customer_buy_price"] = 365
    position["position_ref"] = digest(position)
    inputs = {"position_facts": deepcopy(position), "market_reference": deepcopy(market), "ledger_evidence": ledger}
    if fault != "missing_posting":
        inputs["native_bank_quote"] = posting
    context = prepare_context(store.root, SYMBOL, inputs)
    health = {"target_symbol": SYMBOL, "context_id": context["context_id"], "has_df": True,
              "prepared_at": context["prepared_at"], "ledger_evidence": ledger,
              "position_facts": position, "market_reference": market}
    final = proposal(context["context_id"])
    final.update(verdict="ACCUMULATE", alloc_cny=0, exit_intent=None)
    final["_raw_proposal"]["verdict"] = "ACCUMULATE"
    final["holder_direction"]["basis"] = BANK_ENTRY_COST_BASIS
    final["reasoning_review"]["checks"].update(arithmetic="passed", time_and_units="passed")
    if observed_ask:
        final["holder_direction"].update(basis="market_only_for_holder", entry_quote_condition=ENTRY_QUOTE_CONDITION)
        if fault == "unrecognized_enum":
            final["holder_direction"]["entry_quote_condition"] = "take_at_any_price"
        if fault == "model_price_cap":
            final["holder_direction"]["entry_quote_ask"] = 999
        final["_raw_proposal"]["holder_direction"] = deepcopy(final["holder_direction"])
        if fault != "missing_health_posting":
            health["native_bank_quote"] = posting
    if defense:
        from openinvest.core.committee.cio_parse import parse_cio_memo

        restricted = parse_cio_memo("", fields={"verdict": "BUY", "confidence": 0.8, "suggested_alloc_cny": 100},
                                    defense_flag_on=True)
        assert restricted["verdict"] == "ACCUMULATE"
        for key in ("verdict", "alloc_cny", "constraint_reason", "decision_status", "_original_verdict", "_defense_downgrade"):
            final[key] = restricted[key]
        final["_raw_proposal"]["verdict"] = restricted["_raw_proposal"]["verdict"]
        if fault != "missing_health_posting":
            health["native_bank_quote"] = posting
        if fault == "unmarked_resize":
            del final["_defense_downgrade"]
    if reassessment:
        from tests.test_review_plans_quality import _next_posting_spec

        spec = _next_posting_spec(datetime.now(timezone.utc) + timedelta(minutes=15))
        final["reassessment_plan"] = spec
        final["_raw_proposal"]["reassessment_plan"] = deepcopy(spec)
    enforce_input_health(final, health)
    if reassessment:
        enforce_input_health(final, health)
    direction = direction_projection(final, personal_only=True)
    if reassessment or fault in ("missing_health_posting", "unrecognized_enum", "model_price_cap", "unmarked_resize"):
        assert direction is None
        assert not advice_qualified(final)
    else:
        assert direction
        if observed_ask:
            assert direction["entry_quote_condition"]["ask"] == posting["ask"]
            assert "370.35" in display_text(final) and "380" not in display_text(final)
    if fault == "changed_projection_ask":
        final["holder_direction_display"]["entry_quote_condition"]["ask"] += 1
    if fault == "stripped_condition":
        del final["holder_direction"]["entry_quote_condition"]
        del final["holder_direction_display"]["entry_quote_condition"]
    if fault == "market_mismatch":
        health["market_reference"]["price"] = 360
    if fault == "position_mismatch":
        health["position_facts"]["cost"]["value"] = 379
    if fault == "expiry_extended":
        final["holder_direction_display"]["market_valid_until"] = (observation + timedelta(hours=1)).isoformat()
    evidence = record_decision(store.root, SYMBOL, {}, final, health,
                               context_id=context["context_id"], defer_generation=True)
    seal_decision_transcript(store.root, evidence, "frozen synthetic conditional direction", publish=True)
    if reassessment:
        from openinvest.services.review_plans import persist_decision_plans

        persist_decision_plans(store, SYMBOL, final, evidence["decision_id"])
    return evidence, quote_id


@pytest.mark.parametrize("observed_ask", [False, True])
@pytest.mark.parametrize("fault", [None, "missing_health_posting", "unmarked_resize"])
def test_native_backend_buy_restriction_preserves_only_bound_amount_free_direction(published_risk, observed_ask, fault):
    store, _, _ = published_risk
    decision, _ = _record_condition(store, observed_ask=observed_ask, defense=True, fault=fault)
    path = store.root / ".evidence/decisions" / (decision["decision_id"] + ".json")
    sealed = json.loads(path.read_text())["payload"]["validated_proposal"]
    assert sealed["verdict"] == "ACCUMULATE" and sealed["alloc_cny"] == 0
    projection = direction_projection(sealed, personal_only=True)
    assert bool(projection) is (fault is None)
    if projection:
        assert projection["direction"] == "ACCUMULATE" and projection["trade_authorized"] is False
    assert current_decision(store.root, decision, SYMBOL, purpose="display") is (fault is None)
    assert not current_decision(store.root, decision, SYMBOL, purpose="execution")


@pytest.mark.parametrize("fault", [None, "unmarked_resize"])
def test_native_backend_buy_restriction_can_keep_the_review_only_plan(published_risk, fault):
    from openinvest.services.review_plans import _key, plan_qualification

    store, _, _ = published_risk
    decision, _ = _record_condition(store, observed_ask=True, defense=True, reassessment=True, fault=fault)
    saved = store.state_get(_key(SYMBOL, "reassessment"))
    assert not current_decision(store.root, decision, SYMBOL, purpose="display")
    assert not current_decision(store.root, decision, SYMBOL, purpose="execution")
    if fault is None:
        assert saved["state"] == "active" and saved["execution_authorized"] is False
        assert plan_qualification(store, SYMBOL, saved, purpose="reassessment")["allowed"]
    else:
        assert not saved


def test_current_conditional_direction_rechecks_exact_posting_and_cannot_execute(published_risk):
    store, _, _ = published_risk
    evidence, quote_id = _record_condition(store)
    assert current_decision(store.root, evidence, SYMBOL, purpose="display")
    assert not current_decision(store.root, evidence, SYMBOL, purpose="execution")
    Eligibility(store.data_root).revoke(quote_id, "synthetic quote withdrawn")
    assert not current_decision(store.root, evidence, SYMBOL, purpose="display")


@pytest.mark.parametrize("fault", ["invented_ask", "missing_posting", "market_mismatch", "position_mismatch", "expiry_extended"])
def test_read_requires_the_exact_sealed_cost_comparison(published_risk, fault):
    store, _, _ = published_risk
    evidence, _ = _record_condition(store, fault=fault)
    assert not current_decision(store.root, evidence, SYMBOL, purpose="display")
    assert not current_decision(store.root, evidence, SYMBOL, purpose="execution")


def test_amount_free_cost_direction_waits_for_new_qualified_risk(published_risk):
    store, outbox, event = published_risk
    evidence, _ = _record_condition(store)
    assert current_decision(store.root, evidence, SYMBOL, purpose="display")
    _enqueue_risk(outbox, event, now=datetime.now(timezone.utc))
    assert not current_decision(store.root, evidence, SYMBOL, purpose="display")


def test_public_ask_condition_can_display_but_cannot_execute_and_respects_revocation(published_risk):
    store, _, _ = published_risk
    decision, quote_id = _record_condition(store, observed_ask=True)
    assert current_decision(store.root, decision, SYMBOL, purpose="display")
    assert not current_decision(store.root, decision, SYMBOL, purpose="execution")
    Eligibility(store.data_root).revoke(quote_id, "synthetic quote withdrawn")
    assert not current_decision(store.root, decision, SYMBOL, purpose="display")


@pytest.mark.parametrize("fault", ["missing_posting", "missing_health_posting", "changed_projection_ask",
                                  "stripped_condition", "unrecognized_enum", "model_price_cap", "stale"])
def test_public_ask_condition_fails_closed_without_the_exact_usable_quote(published_risk, monkeypatch, fault):
    store, _, _ = published_risk
    decision, _ = _record_condition(store, observed_ask=True, fault=fault)
    if fault == "stale":
        future = datetime.now(timezone.utc) + timedelta(minutes=26)
        monkeypatch.setattr("openinvest.core.decision_evidence.utc_now", lambda: future)
    assert not current_decision(store.root, decision, SYMBOL, purpose="display")
    assert not current_decision(store.root, decision, SYMBOL, purpose="execution")
