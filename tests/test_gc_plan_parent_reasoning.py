"""GC=F review plans keep the prior reasoning without confusing bank and COMEX quotes."""
import json

import pytest

from openinvest.core import decision_evidence as evidence
from openinvest.core.evidence_eligibility import digest
from openinvest.core.memory_store import MemoryStore
from openinvest.services import review_plans
from openinvest.services.position_facts import build_market_reference
from openinvest.utils import market_observation
from tests.test_market_reference import NOW, frame


SYMBOL = "GC=F"
SUPPORT = "The original futures recovery was weak."
COUNTER = "The earlier range is still intact."
OLD_HORIZON = "Five completed futures sessions from the original assessment."


def _plan(value, op):
    return {"conditions": [{"metric": "quote_price", "op": op, "unit": "USD/oz", "value": value}],
            "intent": "review_only", "expires_at": "2026-11-15T00:00:00+00:00"}


def _plan_context(monkeypatch, tmp_path, source, *, passed=True):
    store = MemoryStore(tmp_path / "memory")
    store.write("portfolio", "portfolio", {"holdings": [], "cash": {}}, "Synthetic")
    monkeypatch.setattr(evidence, "utc_now", lambda: NOW)
    monkeypatch.setattr(review_plans, "_now", lambda explicit=None: explicit or NOW)
    monkeypatch.setattr(market_observation, "observation_now", lambda: NOW)
    rows = frame(closed=source == "completed")
    reference = build_market_reference(SYMBOL, frame=rows, current_price=3954.5)
    snapshot = evidence.market_snapshot(rows)
    inputs = {"ohlcv_snapshot": snapshot, "market_reference": reference}
    if source == "missing":
        inputs.pop("ohlcv_snapshot")
    elif source == "bank":
        reference.update(currency="CNY", unit="g", price_basis="native_bank_bid_ask_midpoint")
    elif source == "private_conversion":
        reference.update(currency="CNY", unit="g", price_basis="futures_fx_reference")
    elif source == "wrong_reference":
        reference["source_ref"] = "market_reference:" + "1" * 64
    elif source == "false_provider":
        snapshot["source_observation"]["provider_symbol"] = "GC_OTHER"
    opportunity, risk = _plan(4000, ">"), _plan(3900, "<")
    raw = {"verdict": "HOLD", "market_assessment": {
        "direction": "uncertain", "horizon": OLD_HORIZON, "support": SUPPORT, "counterevidence": COUNTER},
        "alternatives": [{"kind": "HOLD_EXISTING", "applicability": "applicable",
                          "support": "The legacy position keeps exposure to a recovery."}],
        "review_plan": opportunity, "risk_review_plan": risk}
    checked = {**raw, "decision_status": "READY", "reasoning_review": {"status": "passed" if passed else "failed"}}
    previous = evidence.prepare_context(store.root, SYMBOL, inputs)
    decision = evidence.record_decision(store.root, SYMBOL, raw, checked, {}, context_id=previous["context_id"])
    ident = decision["decision_id"]
    transcript = store.root / ".evidence/transcripts" / (ident + ".json")
    evidence._write_once(transcript, {"text": "Entire original transcript stays private."})
    transcript.with_suffix(".md").write_text("Entire original transcript stays private.")
    review_plans.update_plan(store, SYMBOL, opportunity, evidence_id=ident, now=NOW)
    review_plans.update_plan(store, SYMBOL, risk, evidence_id=ident, now=NOW, purpose="risk")
    return store, previous, reference


@pytest.mark.parametrize("source", ["current", "completed", "missing", "bank", "private_conversion",
                                    "wrong_reference", "false_provider"])
def test_gc_verified_parent_preserves_horizon_and_only_projects_its_exact_native_market_ref(monkeypatch, tmp_path, source):
    store, previous, reference = _plan_context(monkeypatch, tmp_path, source)
    brief = review_plans.plan_brief(store, SYMBOL)
    for text in (SUPPORT, COUNTER, OLD_HORIZON, f'"analysis_as_of": "{previous["prepared_at"]}"'):
        assert brief.count(text) == 1
    assert "Entire original transcript stays private" not in brief
    assert "The legacy position keeps exposure to a recovery." in brief
    assert "original_bank_posting" not in brief and "native_bank_bid_ask_midpoint" not in brief
    assert len(brief.plan_refs) == len(brief.plan_bindings) == 2
    assert len({ref["parent_reasoning_sha256"] for ref in brief.plan_refs}) == 1
    slots = [review_plans.plan_brief(store, SYMBOL, purpose=slot) for slot in ("review", "risk")]
    assert all(slot.count(SUPPORT) == 1 for slot in slots)
    if source in {"current", "completed"}:
        assert all(text in brief for text in ("COMEX", "USD", "oz", "yfinance", reference["source_ref"], reference["asof"]))
        assert "original_market_reference_status" not in brief
    else:
        assert '"original_market_reference_status": "unknown"' in brief
        assert reference["source_ref"] not in brief


def test_mutated_gc_parent_quote_cannot_survive_sealed_successor_plan_refs(monkeypatch, tmp_path):
    store, previous, reference = _plan_context(monkeypatch, tmp_path, "current")
    brief = review_plans.plan_brief(store, SYMBOL)
    successor = evidence.prepare_context(store.root, SYMBOL, {"portfolio_summary": brief,
        "prior_decision_ref": brief.prior_decision_ref,
        "source_plan_refs": brief.plan_refs, "source_plan_bindings": brief.plan_bindings})
    assert evidence.load_context(store.root, successor["context_id"], SYMBOL)["inputs"]["source_plan_refs"] == brief.plan_refs
    path = store.root / ".evidence/contexts" / (previous["context_id"] + ".json")
    modified = json.loads(path.read_text())
    assert modified["payload"]["inputs"]["market_reference"] == reference
    modified["payload"]["inputs"]["market_reference"]["price"] = 5000
    modified["sha256"] = digest(modified["payload"])
    path.write_text(json.dumps(modified))
    with pytest.raises(ValueError, match="plan_parent_reasoning_changed"):
        evidence.load_context(store.root, successor["context_id"], SYMBOL)


def test_unreviewed_gc_plan_does_not_expose_prior_reasoning(monkeypatch, tmp_path):
    store, _, _ = _plan_context(monkeypatch, tmp_path, "current", passed=False)
    brief = review_plans.plan_brief(store, SYMBOL)
    assert SUPPORT not in brief and OLD_HORIZON not in brief
    assert all("parent_reasoning_sha256" not in ref for ref in brief.plan_refs)
