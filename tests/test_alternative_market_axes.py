import json

import pytest

from openinvest.core.committee.reasoning_quality import CHECKS, alternative_contract, make_request
from openinvest.core.evidence_eligibility import digest
from openinvest.services.reasoning_review import review_once
from tests.integrity_helpers import exit_alternatives
from tests.test_reasoning_review_flow import transcript


def options(add_market, applicability="not_applicable"):
    rows = exit_alternatives(applicability="applicable", market="mixed")
    rows[1]["applicability"] = applicability
    if add_market is None:
        del rows[1]["market_evaluation"]
    else:
        rows[1]["market_evaluation"] = add_market
    return rows


@pytest.mark.parametrize(("market", "account"), [
    ("favorable", "not_applicable"), ("unfavorable", "applicable"),
    ("mixed", "unknown"), ("unknown", "applicable"),
])
def test_market_judgment_does_not_choose_account_feasibility_or_direction(market, account):
    fields = {"verdict": "HOLD", "alternatives": options(market, account),
              "market_assessment": {"event": "terminal_return", "direction": "bullish", "horizon": "five sessions"}}
    assert alternative_contract(fields) == {"valid": True}
    assert fields["verdict"] == "HOLD"


@pytest.mark.parametrize("bad", [None, "not_applicable", "", {}, 1])
def test_invalid_new_option_is_rejected_before_real_verifier_dispatch(bad):
    req = make_request(sources={}, proposal={"fields": {"alternatives": options(bad)}, "memo": "Synthetic."})
    assert req["verifier_contract"]["schema_version"] == 4
    def unexpected(*a, **kw):
        pytest.fail("invalid option reached model verifier")
    review = review_once(req, memory_root=None, agent_factory=unexpected, ask=unexpected, asset="TEST")
    assert review["status"] == "failed" and review["contract_error"] == "alternative_market_evaluation"
    assert review["alternative_kind"] == "ADD" and not review["trade_authorized"]


def test_coordinator_records_bad_option_as_review_required_without_issuing_verifier(tmp_path, monkeypatch):
    from openinvest.core.runner.coordinator import save_committee_transcript
    from tests.integrity_helpers import context_id
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    ctx = context_id("SYNTHETIC", current_price=100)
    wire = transcript(options(None, "applicable"))
    result = save_committee_transcript("SYNTHETIC", wire, provider="unit", model="synthetic-model", context_id=ctx)
    verdict = result["verdict"]
    assert verdict["reasoning_review"]["contract_error"] == "alternative_market_evaluation"
    assert verdict["decision_status"] == "REVIEW_REQUIRED" and verdict["alloc_cny"] == 0
    assert verdict["_raw_proposal"]["verdict"] == "HOLD"
    assert json.loads((tmp_path / "memory/.evidence/submissions" / (ctx + ".json")).read_text())["payload"]["transcript"] == wire


def test_direct_committee_rejects_invalid_market_axis_even_when_agent_would_approve(monkeypatch):
    from openinvest.core.committee import debate
    from tests.test_financial_scenario_pipeline import RISK, inputs, SYM
    position, fields = inputs("correct")
    fields["alternatives"] = options("not_applicable")
    monkeypatch.setenv("INVEST_FORCE_JSON_OUTPUT", "1")

    class Agent:
        last_tool_calls = []
        def __init__(self, role):
            self.role = role
        def run(self, prompt):
            if self.role == "reasoning_verifier":
                pytest.fail("Invalid CIO input reached verifier")
            if self.role == "cio":
                return json.dumps(fields)
            return RISK if self.role == "risk" else "SIGNAL: neutral\nSTRENGTH: 4"
        def tool_call_summary(self):
            return ""

    monkeypatch.setattr(debate, "_create_agent", lambda p, role="unknown", **kw: Agent(role))
    result = debate.run_committee(asset={"symbol": SYM}, market_data="Synthetic", macro_view="Synthetic",
        portfolio_summary="Synthetic", position_facts=position, current_price=99.7565,
        persist_to_memory=False, max_debate_rounds=1)
    verdict = result["verdict"]
    assert verdict["reasoning_review"]["contract_error"] == "alternative_market_evaluation"
    assert verdict["_raw_proposal"]["verdict"] == "BUY" and verdict["alloc_cny"] == 0


@pytest.mark.parametrize("version", [2, 3])
def test_issued_receipt_is_read_back_unchanged_and_unsupported_versions_fail(tmp_path, monkeypatch, version):
    rows = [{"kind": kind, "applicability": "unknown", "market_evaluation": "unknown", "exit_intent": intent}
            for kind, intent in (("HOLD_EXISTING", None), ("ADD", None),
                                 ("REDUCE_RISK", "risk_reduction"), ("TACTICAL_REENTRY", "tactical_reentry"))]
    if version == 2:
        for row in rows:
            del row["market_evaluation"]
    req = make_request(sources={}, proposal={"fields": {"alternatives": rows}})
    req["verifier_contract"]["schema_version"] = version
    req["request_sha256"] = digest({k: v for k, v in req.items() if k != "request_sha256"})
    root = tmp_path / "memory"
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    args = dict(memory_root=root, agent_factory=None, ask=None, asset="TEST", backend_allowed=False)
    from openinvest.services.reasoning_review import _save
    assert review_once(req, **args)["contract_error"] == "unissued_or_unsupported_verifier_contract"
    key = req["request_sha256"]
    directory = root / ".evidence/reasoning"
    # Historical requests generated by the original protocol.
    _save(directory / "drafts" / (key + ".json"), {"request": req})
    _save(directory / "receipts" / (key + ".json"), {
        "request_sha256": key, "state":"awaiting_external", "review":{"status":"unavailable"},
        "attempts":1, "external_allowed":True})
    check = json.dumps({"request_sha256": req["request_sha256"], "checks": {k:"passed" for k in CHECKS}, "issues":[]})
    done = review_once(req, external_raw=check, **args)
    assert done["status"] == "passed"
    path = root / ".evidence/reasoning/receipts" / (req["request_sha256"] + ".json")
    old = path.read_bytes()
    assert review_once(req, **args)["replayed"]
    assert path.read_bytes() == old
    for version in (None, 1, 5, True, "3"):
        assert not alternative_contract({"alternatives": options("mixed")}, schema_version=version)["valid"]


def exit_proposal(intent, verdict="TRIM"):
    return {
        "verdict": verdict, "exit_intent": intent, "alternatives": exit_alternatives(),
        "market_assessment": {"event": "terminal_return", "direction": "bullish", "horizon": "five sessions"},
    }


@pytest.mark.parametrize("intent", ["risk_reduction", "thesis_invalidated"])
def test_bullish_terminal_forecast_allows_an_exit_without_a_buyback(intent):
    proposal = exit_proposal(intent)
    assert alternative_contract(proposal) == {"valid": True}
    assert "reentry_price" not in proposal and proposal["market_assessment"]["direction"] == "bullish"


@pytest.mark.parametrize(("kind", "missing"), [
    ("REDUCE_RISK", "exit_intent"), ("THESIS_EXIT", "support"),
    ("TACTICAL_REENTRY", "counterevidence"),
])
def test_each_exit_carries_its_own_purpose_and_evidence_even_when_holding(kind, missing):
    proposal = exit_proposal(None, "HOLD")
    row = next(option for option in proposal["alternatives"] if option["kind"] == kind)
    del row[missing]
    assert alternative_contract(proposal) == {"valid": False, "reason": "alternative_" + missing, "kind": kind}


def test_liquidity_exit_requires_its_own_option_and_selected_purpose():
    proposal = exit_proposal("liquidity_need", "SELL")
    assert alternative_contract(proposal)["reason"] == "chosen_exit_intent"
    proposal["alternatives"].append({
        "kind": "LIQUIDITY_EXIT", "exit_intent": "liquidity_need", "support": "Confirmed short-term need",
        "counterevidence": "Other liquid holdings are available", "market_evaluation": "unknown",
        "applicability": "applicable",
    })
    assert alternative_contract(proposal) == {"valid": True}
    proposal["verdict"] = "HOLD"
    assert alternative_contract(proposal)["reason"] == "chosen_exit_intent"


def test_first_touch_path_is_required_only_for_the_selected_tactical_exit():
    proposal = exit_proposal("tactical_reentry")
    assert alternative_contract(proposal)["reason"] == "tactical_exit_path_missing"
    proposal.update(reentry_condition="Reassess at a lower executable ask.",
                    expected_path="A retracement is possible. First-touch probability is unknown.")
    assert alternative_contract(proposal)["valid"]
    proposal["trim_reason"] = "stop_loss"
    assert alternative_contract(proposal)["reason"] == "tactical_exit_reason_conflict"


def test_selected_action_cannot_be_inferred_from_a_bullish_forecast():
    proposal = exit_proposal(None)
    del proposal["verdict"]
    assert alternative_contract(proposal)["reason"] == "chosen_action_missing"


def test_json_number_cannot_be_used_as_tactical_path_evidence():
    from openinvest.core.committee.cio_parse import parse_cio_memo

    fields = exit_proposal("tactical_reentry")
    fields.update(expected_path=45, reentry_condition="Reassess at a lower ask")
    raw = parse_cio_memo("Fixture", fields=fields)["_raw_proposal"]
    assert alternative_contract(raw)["reason"] == "tactical_exit_path_missing"


@pytest.mark.parametrize("event", ["first_touch", "above_break_even"])
def test_other_events_cannot_bind_to_the_registered_terminal_direction(event):
    from openinvest.core.evaluation_protocol import retain_bound_forecast_target

    target = {"instrument": "TEST", "currency": "USD", "unit": "share", "feed": "fixture",
              "roll_rule": "fixed", "horizon_sessions": 5, "anchor_sha256": "9" * 64}
    proposal = exit_proposal("risk_reduction")
    proposal["market_assessment"].update(event=event, forecast_target=target)
    retain_bound_forecast_target(proposal, {"target": target})
    assert "forecast_target" not in proposal["market_assessment"]
    assert proposal["verdict"] == "TRIM"
    assert alternative_contract(proposal)["reason"] == "market_forecast_binding"


def test_uncertain_answer_can_retain_the_registered_question():
    from openinvest.core.evaluation_protocol import retain_bound_forecast_target

    target = {"instrument": "TEST", "currency": "USD", "unit": "share", "feed": "fixture",
              "roll_rule": "fixed", "horizon_sessions": 5, "anchor_sha256": "9" * 64}
    proposal = exit_proposal(None, "HOLD")
    proposal["market_assessment"].update(direction="uncertain", forecast_target=target)
    retain_bound_forecast_target(proposal, {"target": target})
    assert proposal["market_assessment"]["forecast_target"] == target


@pytest.mark.parametrize("key", ["review_plan", "risk_review_plan", "reassessment_plan"])
def test_explicit_plan_expiry_requires_an_absolute_instant(key):
    from openinvest.core.committee.scenarios import narrative_schema_errors

    plan = {"conditions": [], "logic": "all", "change_reason": "Review a new quote"}
    if key in ("reassessment_plan", "review_plan"):
        plan["next_bank_posting"] = True
    for invalid in ("09:22 Taipei", "2026-08-26T09:22:00", None):
        errors = narrative_schema_errors({key: {**plan, "expires_at": invalid}})
        assert {"code": "proposal_schema_invalid", "path": key + ".expires_at"} in errors
    assert narrative_schema_errors({key: {**plan, "expires_at": "2026-08-26T17:22:00+08:00"}}) == []
