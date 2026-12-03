"""Registered public targets reach the real committee and its immutable decision ledger."""
import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from openinvest.core import decision_evidence
from openinvest.core.committee import reasoning_quality
from openinvest.core.evidence_eligibility import digest
from openinvest.core.learning_control import ResearchJournal
from openinvest.core.memory_store import MemoryStore
from openinvest.core.runner.session import run_committee_for_symbol
from openinvest.utils import llm
from tests.integrity_helpers import exit_alternatives
from tests.test_evaluation_protocol import protocol as evaluation_protocol


@pytest.mark.parametrize("reply_kind", ["json", "text", "different_scope", "omitted_scope"])
def test_bound_market_target_survives_real_committee_review_and_persistence(tmp_path, monkeypatch, reply_kind):
    symbol = "TEST.AX"
    memory = tmp_path / "memory"
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", memory)
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setenv("LLM_MODEL", "fixture-model")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    monkeypatch.setattr(llm, "supports_json_output", lambda: reply_kind != "text")
    store = MemoryStore(memory)
    store.write("strategy", "strategy", {"target_assets": [{"symbol": symbol}]}, "")
    store.write("portfolio", "portfolio", {"cash": {"AUD": 1000}, "holdings": []}, "")
    store.write("user", "user", {}, "")

    frozen_at = datetime.now(timezone.utc) + timedelta(minutes=1)
    start = frozen_at + timedelta(minutes=1)
    end = start + timedelta(days=90)
    legacy = {**evaluation_protocol(), "designation": "prospective_investment_evaluation",
              "final_start": start.isoformat(), "final_end": end.isoformat(), "model_version": "fixture-model"}
    market = {"instrument": symbol, "currency": "AUD", "unit": "share", "feed": "fixture-feed",
              "roll_rule": "fixed", "horizon_sessions": 5}
    offsets = [0] if reply_kind == "text" else [0, 1, 2, 5, 6, 7]
    calendar = [(start + timedelta(days=offset)).isoformat() for offset in offsets]
    protocol = {**market, "schema": "openinvest.shadow_score.v1", "designation": "prospective",
                "candidate_id": "role-target", "model_version": "fixture-model",
                "version_sha256": {"code": decision_evidence.code_version()}, "slots": [0],
                "calendar": calendar, "blocks": [[start.isoformat(), end.isoformat()]],
                "deadline_seconds": 60, "frozen_at": frozen_at.isoformat(), "stop_at": end.isoformat()}
    quote = {"instrument": symbol, "currency": "AUD", "unit": "share", "feed": "fixture-feed",
             "mark": 100, "session": 0, "received_at": start.isoformat()}
    ResearchJournal(tmp_path).register({"id": "role-target", "shadow_protocol_sha256": digest(protocol)}, legacy)
    integrity = tmp_path / "integrity"
    artifacts = {}
    for key, payload, reviewed in (("protocol", protocol, frozen_at), ("quote:" + digest(quote), quote, start)):
        artifacts["shadow:role-target:" + key] = {"sha256": digest(payload), "source_validity": "valid",
            "origin": "prospective", "allowed_uses": ["evaluate"], "parents": [], "review_id": "fixture",
            "reviewed_at": reviewed.isoformat()}
    (integrity / "eligibility.json").write_text(json.dumps({"schema": 1, "artifacts": artifacts}))
    (integrity / "exclusions.jsonl").touch()

    target = {**market, "anchor_sha256": digest(quote)}
    request = {"protocol": protocol, "anchor": quote}
    clock = [start + timedelta(seconds=5)]
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: clock[0])
    prices = pd.DataFrame({"Close": range(100, 400)}, index=pd.bdate_range(end=start.date(), periods=300))
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data", lambda *a, **kw: prices)
    monkeypatch.setattr("openinvest.utils.exchange_fee.get_history_data", lambda *a, **kw: prices)

    class ForecastAgent:
        def __init__(self, role):
            self.role = role
            self.last_tool_calls = []

        def run(self, prompt):
            if self.role == "reasoning_verifier":
                packet = json.loads(prompt)
                assert packet["sources"]["forecast_evaluation"]["value"]["target"] == target
                return json.dumps({"request_sha256": packet["request_sha256"],
                                   "checks": {check: "passed" for check in reasoning_quality.CHECKS}, "issues": []})
            if self.role in ("quant", "risk"):
                analyst_scope = prompt.split("=== REGISTERED MARKET QUESTION ===\n", 1)[1].split("\n", 1)[1]
                registered = json.JSONDecoder().raw_decode(analyst_scope)[0]
                assert registered["target"] == target and registered["anchor_mark"] == quote["mark"]
                assert registered["forecast_endpoint"] == (calendar[5] if len(calendar) > 5 else None)
            if self.role != "cio":
                return "SIGNAL: unknown\nMARKET_RISK: ordinary\nLIQUIDITY: unknown\nSTRENGTH: 3\nONE_LINER: fixture"
            market_scope = prompt.split("=== REGISTERED FORECAST TARGET ===\n", 1)[1].split("\n", 1)[1]
            assert json.JSONDecoder().raw_decode(market_scope)[0]["target"] == target
            market = {"event": "terminal_return", "direction": "bullish", "horizon": "five sessions"}
            if reply_kind != "omitted_scope":
                market["forecast_target"] = dict(target)
            if reply_kind == "different_scope":
                market["forecast_target"]["currency"] = "USD"
            alternatives = exit_alternatives()
            clock[0] += timedelta(seconds=5)
            if reply_kind == "text":
                return ("VERDICT: HOLD\nCONFIDENCE: 0.6\nDOMINANT_VIEW: quant\nSUGGESTED_ALLOC_CNY: 0\n"
                        + "MARKET_ASSESSMENT_JSON: " + json.dumps(market) + "\n"
                        + "ALTERNATIVES_JSON: " + json.dumps(alternatives))
            return json.dumps({"verdict": "HOLD", "confidence": 0.6, "dominant_view": "quant",
                               "suggested_alloc_cny": 0, "market_assessment": market,
                               "alternatives": alternatives, "memo": "Fixture market direction."})

        def tool_call_summary(self):
            return ""

    monkeypatch.setattr("openinvest.core.committee.debate._create_agent",
                        lambda _prompt, **kwargs: ForecastAgent(kwargs["role"]))
    options = dict(max_debate_rounds=1, shared_macro_view="Market context fixture", event_brief="",
                   portfolio_summary_override="Fixture portfolio", prior_insights_override="",
                   sentiment_brief="fixture", valuation_brief_override="")
    with pytest.raises(ValueError, match="as-of anchor"):
        run_committee_for_symbol(symbol, forecast_request={**request, "anchor": {**quote, "mark": 200}}, **options)
    verdict = run_committee_for_symbol(symbol, forecast_request=request, **options)["verdict"]
    assert verdict["reasoning_review"]["status"] == "passed", verdict
    assert verdict["verdict"] == "HOLD" and verdict["alloc_cny"] == 0
    saved = json.loads((memory / ".evidence/decisions" / (verdict["decision_id"] + ".json")).read_text())
    assert saved["sha256"] == digest(saved["payload"])
    sealed = saved["payload"]
    assert sealed["raw_proposal"]["fields"]["market_assessment"]["direction"] == "bullish"
    final = sealed["validated_proposal"]["market_assessment"]
    if reply_kind in {"json", "text"}:
        assert final["forecast_target"] == target
    else:
        assert "forecast_target" not in final
