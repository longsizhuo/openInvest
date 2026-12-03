import json

import pytest

from openinvest.core.committee.reasoning_quality import CHECKS, alternative_contract, make_request
from openinvest.core.evidence_eligibility import digest
from openinvest.services.reasoning_review import review_once
from tests.test_reasoning_review_flow import transcript


def options(add_market, applicability="not_applicable"):
    rows = [{"kind": k, "applicability": "applicable", "market_evaluation": "mixed",
             "exit_intent": {"REDUCE_RISK": "risk_reduction", "TACTICAL_REENTRY": "tactical_reentry"}.get(k)}
            for k in ("HOLD_EXISTING", "ADD", "REDUCE_RISK", "TACTICAL_REENTRY")]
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
    fields = {"verdict": "HOLD", "alternatives": options(market, account)}
    assert alternative_contract(fields) == {"valid": True}
    assert fields["verdict"] == "HOLD"


@pytest.mark.parametrize("bad", [None, "not_applicable", "", {}, 1])
def test_invalid_new_option_is_rejected_before_real_verifier_dispatch(bad):
    req = make_request(sources={}, proposal={"fields": {"alternatives": options(bad)}, "memo": "Synthetic."})
    assert req["verifier_contract"]["schema_version"] == 3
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


def test_issued_v2_receipt_is_read_back_unchanged_and_unsupported_versions_fail(tmp_path, monkeypatch):
    req = make_request(sources={}, proposal={"fields": {"alternatives": options(None)}})
    req["verifier_contract"]["schema_version"] = 2
    req["request_sha256"] = digest({k: v for k, v in req.items() if k != "request_sha256"})
    root = tmp_path / "memory"
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    args = dict(memory_root=root, agent_factory=None, ask=None, asset="TEST", backend_allowed=False)
    from openinvest.services.reasoning_review import _save
    assert review_once(req, **args)["contract_error"] == "unissued_or_unsupported_verifier_contract"
    key = req["request_sha256"]
    directory = root / ".evidence/reasoning"
    # Historical v2 data generated by the original protocol.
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
    for version in (None, 1, 4, True, "3"):
        assert not alternative_contract({"alternatives": options("mixed")}, schema_version=version)["valid"]
