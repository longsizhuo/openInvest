"""Quality qualification is action-neutral and never turns model failure into HOLD."""
import json

import pytest

from openinvest.core.committee.reasoning_quality import CHECKS,make_request,parse_review,apply_review,alternative_contract


def request():
    return make_request(sources={"market":{"kind":"raw_market","text":"RVOL 0.71"},
                                 "probability":{"kind":"terminal_return","text":"terminal_return; first_touch not provided"}},
                        proposal={"memo":"HOLD, volume increased. End probability proves a lower reentry is unlikely.","wire":"original JSON"},
                        model="synthetic-model")


def response(req,issues=None):
    import copy
    issues=copy.deepcopy(issues or [])
    for issue in issues:
        issue.setdefault('assertion_scope','formal_event_relation' if issue['code']=='terminal_as_first_touch' else 'observed_case_fact')
        ref=issue.get('basis_refs',[{}])[0]
        issue.setdefault('factual_delta',{'asserted_fact_quote':issue.get('claim_quote',''),
            'source_id':ref.get('source_id'),'source_fact_quote':ref.get('quote',''),
            'contradiction':issue.get('explanation','Synthetic factual discrepancy')})
    checks={name:"passed" for name in CHECKS}
    if any(issue["blocking"] for issue in issues):checks["internal_consistency"]="failed"
    return {"request_sha256":req["request_sha256"],"checks":checks,"issues":issues}


def test_current_hard_issue_requires_bound_factual_witness_not_an_investment_opinion():
    req=request();issue={'code':'source_misquotation','blocking':True,'claim_quote':'volume increased.',
        'basis_refs':[{'source_id':'market','quote':'RVOL 0.71'}],'explanation':'Synthetic observed-input mismatch'}
    value=response(req,[issue])
    assert parse_review(json.dumps(value),req)['status']=='failed'
    for change in ('missing_scope','judgment_scope','missing_delta','wrong_claim','wrong_source','wrong_basis'):
        import copy
        bad=copy.deepcopy(value);row=bad['issues'][0]
        if change=='missing_scope':row.pop('assertion_scope')
        elif change=='judgment_scope':row['assertion_scope']='market_judgment'
        elif change=='missing_delta':row.pop('factual_delta')
        elif change=='wrong_claim':row['factual_delta']['asserted_fact_quote']='invented measurement'
        elif change=='wrong_source':row['factual_delta']['source_id']='absent'
        else:row['factual_delta']['source_fact_quote']='RVOL 1.9'
        assert parse_review(json.dumps(bad),req)['status']=='invalid_response',change


def test_statement_scopes_do_not_turn_opinion_or_legacy_records_into_factual_authority():
    req=request()
    assert 'model_market_judgment' in req['proposal_statement_scopes']['market_assessment']
    assert 'market_judgment' not in req['factual_assertion_scopes']
    old={**req,'policy':'cio_reasoning_quality_v5'}
    value=response(old);parsed=parse_review(json.dumps(value),old)
    assert parsed['status']=='passed' and parsed['policy']=='cio_reasoning_quality_v5'
    assert parsed['trade_authorized'] is False and parsed['source_qualification_granted'] is False


def test_previous_model_direction_cannot_become_account_evidence_without_an_active_plan():
    from openinvest.core.committee.reasoning_quality import proposal_sources

    accounts = "[QUALITY_ALERT] Ledger cost must be reconciled.\nVerified paper balance is available."
    previous = '{"direction":"HOLD","execution":"unknown"}'
    sources = proposal_sources({"portfolio_summary": f"{accounts}\n\n=== PREVIOUS COMMITTEE DIRECTION ===\n{previous}"}, {})
    assert sources["account"]["text"] == accounts
    assert sources["model_plans"]["text"] == "not_provided"
    assert sources["prior_decision"]["text"] == previous
    assert sources["prior_decision"]["evidence_class"] == "model_assumption"
    assert sources["model_plans"]["evidence_class"] == "research_plan"


def test_current_and_audit_only_plans_stay_distinct_from_an_earlier_verdict():
    from openinvest.core.committee.reasoning_quality import proposal_sources

    books = "Current account context."
    active = "Reviewed conditional plan."
    retired = "[QUALITY_ALERT] This generated condition is archived."
    earlier = "An earlier recommendation, execution unknown."
    summary = "\n".join((books, "=== EXISTING REVIEW PLAN ===", active, "=== REVIEW PLAN AUDIT ===", retired,
                        "=== PREVIOUS COMMITTEE DIRECTION ===", earlier))
    sources = proposal_sources({"portfolio_summary": summary}, {})
    assert sources["account"]["text"] == books
    assert sources["model_plans"]["text"] == f"{active}\n{retired}"
    assert sources["prior_decision"]["text"] == earlier


def test_correct_hold_with_unknown_budget_can_pass_without_permission_to_trade_or_learn():
    req=request();result=parse_review(json.dumps(response(req)),req)
    assert result["status"]=="passed" and not result["trade_authorized"] and not result["source_qualification_granted"]
    proposal={"verdict":"HOLD","alloc_cny":0,"decision_status":"READY"}
    apply_review(proposal,result)
    assert proposal["verdict"]=="HOLD" and proposal["decision_status"]=="READY"


@pytest.mark.parametrize("unit", ["CNY/g", " CNY/克 "])
def test_verifier_can_check_native_plan_implications_without_a_live_quote(unit):
    plan = {"logic": "all", "conditions": [
        {"metric": "bank_bid", "op": ">=", "value": 722.5, "unit": unit},
        {"metric": "bank_ask", "op": ">", "value": 719.55, "unit": unit},
    ]}
    payload = {"fields": {"verdict": "HOLD", "review_plan": plan}, "memo": "Conditional review."}
    req = make_request(sources={"position": {"value": {"symbol": "BOT-CNY-GOLD"}}}, proposal=payload)
    math_source = req["sources"]["review_plan_math"]
    assert math_source["kind"] == "condition_implications_not_quote_or_forecast"
    assert math_source["value"]["ask_lower_conditions_implied_by_bid_or_midpoint"] == [1]
    assert math_source["value"]["ask_lower_bound_before_fees"]["value"] == "722.5"
    assert req["proposal"]["fields"]["review_plan"] == plan
    other = make_request(sources={"position": {"value": {"symbol": "GC=F"}}}, proposal=payload)
    assert "review_plan_math" not in other["sources"]


def test_bound_material_error_marks_review_required_and_preserves_direction():
    req=request();issue={"code":"terminal_as_first_touch","blocking":True,
        "claim_quote":"End probability proves a lower reentry is unlikely.",
        "basis_refs":[{"source_id":"probability","quote":"terminal_return; first_touch not provided"}],
        "explanation":"The events differ; no probability for first-touch was supplied."}
    result=parse_review(json.dumps(response(req,[issue])),req)
    assert result["status"]=="failed"
    proposal={"verdict":"BUY","alloc_cny":2000,"decision_status":"READY","_raw_proposal":{"verdict":"BUY"}}
    apply_review(proposal,result)
    assert proposal["verdict"]=="BUY" and proposal["alloc_cny"]==0
    assert proposal["decision_status"]=="REVIEW_REQUIRED" and proposal["_raw_proposal"]["verdict"]=="BUY"


def _split_risk_review(*, shared_claim=False, context_id="c" * 32):
    from openinvest.core.committee.reasoning_quality import proposal_sources
    from openinvest.services.position_facts import build_position_facts

    observed = "Bank bid 708.55 CNY/g was the lower end of the preceding five completed postings."
    claim = "The second ask condition supplies independent confirmation."
    risk = {"logic": "all", "expires_at": "2026-12-02T20:00:00+08:00",
            "conditions": [{"metric": "bank_bid", "unit": "CNY/g", "op": "<", "value": 708.55}],
            "change_reason": "Review deterioration if the bank bid falls below the recent range."}
    opportunity = {"logic": "all", "expires_at": risk["expires_at"], "change_reason": claim, "conditions": [
        {"metric": "bank_bid", "op": ">=", "value": 722.50, "unit": "CNY/g"},
        {"metric": "bank_ask", "op": ">", "value": 719.55, "unit": "CNY/g"},
    ]}
    position = build_position_facts("BOT-CNY-GOLD")
    facts = {"market_data": observed, "context_id": context_id,
             "analysis_as_of": "2026-12-01T09:00:00+00:00", "position_facts": position}
    fields = {"verdict": "HOLD", "review_plan": opportunity, "risk_review_plan": risk}
    memo = claim if shared_claim else "Retain the existing exposure while evidence is mixed."
    req = make_request(sources=proposal_sources(facts, {}),
                       proposal={"fields": fields, "memo": memo, "wire": json.dumps(fields)})
    proof = '"ask_lower_conditions_implied_by_bid_or_midpoint": [1]'
    issue = {
        "code": "internal_contradiction", "blocking": True, "claim_quote": claim,
        "basis_refs": [{"source_id": "review_plan_math", "quote": proof}],
        "assertion_scope": "formal_event_relation", "explanation": "The lower ask condition is implied by the bid.",
    }
    reply = response(req, [issue])
    scope = req["risk_plan_scope"]
    reply["risk_plan_attestation"] = {
        "status": "passed", "context_id": scope["context_id"], "risk_plan_sha256": scope["risk_plan_sha256"],
        "checks": dict.fromkeys(("source_attribution", "time_and_units", "trigger_semantics", "constraint_authority"), "passed"),
        "basis_refs": [{"source_id": "market", "quote": observed}],
    }
    context = {"symbol": "BOT-CNY-GOLD", "context_id": facts["context_id"], "inputs": facts}
    return req, reply, fields, context


def test_risk_attestation_does_not_promote_global_failure_and_rechecks_sealed_context():
    from copy import deepcopy

    from openinvest.core.committee.reasoning_quality import risk_plan_review_candidate, risk_plan_review_qualified
    from openinvest.core.decision_evidence import advice_qualified

    request, reply, fields, context = _split_risk_review()
    parsed = parse_review(json.dumps(reply), request)
    assert parsed["status"] == "failed" and parsed["trade_authorized"] is False
    assert parsed["risk_plan_attestation"]["status"] == "passed"
    verdict = {**fields, "decision_status": "READY", "alloc_cny": 1000, "_raw_proposal": deepcopy(fields)}
    apply_review(verdict, parsed)
    assert not advice_qualified(verdict) and verdict["alloc_cny"] == 0
    assert risk_plan_review_candidate(verdict) and risk_plan_review_qualified(verdict, context)

    for key, other in (("context_id", "a" * 32), ("symbol", "GC=F")):
        assert not risk_plan_review_qualified(verdict, {**context, key: other})
    for key, other in (("market_data", "Another source."), ("position_facts", {"symbol": "BOT-CNY-GOLD"}),
                       ("analysis_as_of", "2026-12-01T09:01:00+00:00")):
        stale = {**context, "inputs": {**context["inputs"], key: other}}
        assert not risk_plan_review_qualified(verdict, stale)
    verdict["risk_review_plan"]["change_reason"] = "A different rationale for the same level."
    assert not risk_plan_review_candidate(verdict)


def test_exact_scoped_risk_can_register_and_trigger_under_a_failed_direction(tmp_path, monkeypatch):
    from copy import deepcopy
    from datetime import datetime, timedelta, timezone

    from openinvest.core import decision_evidence
    from openinvest.core.committee.reasoning_quality import risk_plan_review_qualified
    from openinvest.core.evidence_eligibility import digest
    from openinvest.core.memory_store import MemoryStore
    from openinvest.services import review_plans
    from openinvest.services.notification_outbox import NotificationOutbox
    from tests.integrity_helpers import approve
    from tests.test_review_plans_quality import _bank_quote

    at = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: at)
    monkeypatch.setattr(review_plans, "_now", lambda value=None: value or at)
    store = MemoryStore(tmp_path / "memory")
    _, _, _, fixture = _split_risk_review()
    inputs = fixture["inputs"]
    symbol = fixture["symbol"]
    prepared = decision_evidence.prepare_context(store.root, symbol, inputs, model="synthetic")
    request, reply, fields, _ = _split_risk_review(context_id=prepared["context_id"])
    verdict = {**fields, "decision_status": "READY", "alloc_cny": 1000, "_raw_proposal": deepcopy(fields)}
    apply_review(verdict, parse_review(json.dumps(reply), request))
    evidence = decision_evidence.record_decision(store.root, symbol, {}, verdict, {},
                                                 context_id=prepared["context_id"], defer_generation=True)
    decision_evidence.seal_decision_transcript(store.root, evidence, "Synthetic failed review", publish=True)
    review_plans.persist_decision_plans(store, symbol, verdict, evidence["decision_id"])
    saved = verdict["risk_review_plan_state"]
    assert saved["state"] == "active" and saved["execution_authorized"] is False
    assert "review_plan_state" not in verdict
    assert not decision_evidence.current_decision(store.root, evidence, symbol, purpose="display")
    assert not decision_evidence.current_decision(store.root, evidence, symbol, purpose="completion")

    moment = at + timedelta(minutes=1)
    quote = {**_bank_quote(moment, origin="live"), "bid": 707.60, "ask": 716.90}
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    hit = review_plans.observe_native_bank_quote(store, symbol, quote, now=moment)
    assert hit["state"] == "triggered" and hit["plan_id"] == saved["plan_id"]
    with NotificationOutbox(store).connection() as db:
        notice = json.loads(db.execute("SELECT payload FROM notifications").fetchone()[0])
    assert [binding["purpose"] for binding in notice["plan_bindings"]] == ["risk"]
    assert review_plans.plan_notice_current(store, notice, now=moment)

    changed = deepcopy(verdict)
    changed["reasoning_review"]["risk_plan_attestation"]["context_id"] = "a" * 32
    assert not risk_plan_review_qualified(changed, prepared)


@pytest.mark.parametrize("change", ["missing", "wrong_context", "wrong_plan", "failed_risk_check",
                                    "wrong_market", "shared_check_failed", "shared_claim"])
def test_optional_risk_attestation_cannot_salvage_unbound_or_shared_findings(change):
    request, reply, _, _ = _split_risk_review(shared_claim=change == "shared_claim")
    attestation = reply["risk_plan_attestation"]
    if change == "missing":
        del reply["risk_plan_attestation"]
    elif change == "wrong_context":
        attestation["context_id"] = "d" * 32
    elif change == "wrong_plan":
        attestation["risk_plan_sha256"] = "d" * 64
    elif change == "failed_risk_check":
        attestation["checks"]["trigger_semantics"] = "failed"
    elif change == "wrong_market":
        attestation["basis_refs"][0]["quote"] = "Unobserved risk level."
    elif change == "shared_check_failed":
        reply["checks"]["source_attribution"] = "failed"
    parsed = parse_review(json.dumps(reply), request)
    assert parsed["status"] == "failed" and "risk_plan_attestation" not in parsed


def test_fake_quote_and_other_request_hash_are_invalid_review_not_cio_error():
    req=request();value=response(req);value["request_sha256"]="wrong"
    assert parse_review(json.dumps(value),req)["status"]=="invalid_response"
    issue={"code":"source_misquotation","blocking":True,"claim_quote":"invented output",
           "basis_refs":[{"source_id":"market","quote":"RVOL 0.71"}],"explanation":"fake"}
    assert parse_review(json.dumps(response(req,[issue])),req)["status"]=="invalid_response"


def test_unavailable_review_does_not_override_input_failure_or_claim_judgment_error():
    verdict={"verdict":"HOLD","alloc_cny":0,"decision_status":"DATA_UNTRUSTED"}
    apply_review(verdict,{"status":"unavailable"})
    assert verdict["decision_status"]=="DATA_UNTRUSTED"
    assert verdict["reasoning_review"]["status"]=="unavailable"


def test_risk_reduction_and_conditional_tactical_plan_can_both_be_applicable():
    from tests.integrity_helpers import exit_alternatives
    proposal={"verdict":"TRIM","exit_intent":"risk_reduction","alternatives":exit_alternatives(applicability="applicable"),
              "market_assessment":{"event":"terminal_return","direction":"uncertain","horizon":"five sessions"}}
    proposal["alternatives"][-1]["applicability"] = "unknown"
    assert alternative_contract(proposal)["valid"]
    proposal["alternatives"][2]["exit_intent"]="tactical_reentry"
    assert not alternative_contract(proposal)["valid"]


def test_missing_checks_cannot_default_to_pass():
    req=request();value=response(req);value["checks"].pop(next(iter(CHECKS)))
    assert parse_review(json.dumps(value),req)["status"]=="invalid_response"


def test_verifier_receives_the_same_config_policy_without_claiming_user_intent():
    from openinvest.core.committee.reasoning_quality import proposal_sources
    from openinvest.core.config import set_config_override
    set_config_override({"verdict":{"concentration_lens_enabled":False}})
    sources=proposal_sources({"single_invest_cap":1000},{})
    text=sources["constraints"]["text"]
    assert '"concentration_lens_enabled": false' in text
    assert '"authority": "effective_configuration_not_verified_user_intent"' in text
    assert '"legacy_tactical_pnl_filter": "unvalidated_policy_excluded_from_market_judgment"' in text


def test_review_cache_key_changes_with_prompt_or_effective_model_config(monkeypatch):
    import openinvest.core.committee.reasoning_quality as quality
    first=request()["request_sha256"]
    monkeypatch.setattr(quality,"SYSTEM_PROMPT",quality.SYSTEM_PROMPT+"\nChanged verification instruction.")
    second=request()["request_sha256"]
    assert second!=first
    monkeypatch.setenv("LLM_MODEL","synthetic-other-model")
    assert request()["request_sha256"]!=second


def test_malformed_extra_alternative_is_a_contract_failure():
    import pytest
    valid=[{"kind":kind,"market_evaluation":"unknown","applicability":"unknown","exit_intent":{
        "REDUCE_RISK":"risk_reduction","TACTICAL_REENTRY":"tactical_reentry"}.get(kind)}
        for kind in ["HOLD_EXISTING","ADD","REDUCE_RISK","TACTICAL_REENTRY"]]
    for extra in [{"applicability":"unknown"},{"kind":[]},{"kind":"UNKNOWN"},None]:
        assert alternative_contract({"alternatives":[*valid,extra]})=={"valid":False,"reason":"alternative_kind"}


def test_reported_quantitative_error_cannot_be_laundered_by_nonblocking_severity():
    verdict={'verdict':'ACCUMULATE','alloc_cny':1000,'decision_status':'READY'}
    original={'status':'passed','issues':[{'code':'arithmetic_or_unit_error','blocking':False,'claim_quote':'synthetic mathematical defect'}]}
    apply_review(verdict,original)
    assert original['status']=='passed'
    assert verdict['verdict']=='ACCUMULATE' and verdict['alloc_cny']==0 and verdict['decision_status']=='REVIEW_REQUIRED'
    assert verdict['reasoning_review']['status']=='needs_review' and verdict['reasoning_review']['review_status_before_qualification']=='passed'


def test_source_bound_editorial_note_does_not_become_a_new_directional_veto():
    req=request();raw=response(req)
    raw['notes']=[{'kind':'editorial_attribution','claim_quote':'HOLD, volume increased.',
        'basis_refs':[{'source_id':'market','quote':'RVOL 0.71'}],'explanation':'Synthetic note fixture, not a factual-defect assertion.',
        'changes_asserted_fact':False,'changes_evidence_independence':False,'changes_user_authority':False}]
    review=parse_review(json.dumps(raw),req)
    assert review['status']=='passed' and review['notes'] and not review['issues']
    verdict={'verdict':'HOLD','alloc_cny':0};apply_review(verdict,review)
    assert verdict['reasoning_review']['status']=='passed' and verdict['verdict']=='HOLD'


def test_optional_note_requires_verbatim_quotes_but_can_be_omitted():
    req = request()
    review = response(req)
    note = {
        "kind": "judgment_uncertainty",
        "claim_quote": "HOLD, volume only increased.",
        "basis_refs": [{"source_id": "market", "quote": "RVOL 0.71"}],
        "explanation": "Additional context for the reported volume.",
        "changes_asserted_fact": False,
        "changes_evidence_independence": False,
        "changes_user_authority": False,
    }
    review["notes"] = [note]
    assert parse_review(json.dumps(review), req)["error"] == "review_note_scope"

    note["claim_quote"] = "HOLD, volume increased."
    assert parse_review(json.dumps(review), req)["status"] == "passed"

    note["basis_refs"][0]["quote"] = "RVOL 0.7 percent"
    assert parse_review(json.dumps(review), req)["error"] == "review_note_basis"

    review["notes"] = []
    without_notes = parse_review(json.dumps(review), req)
    assert without_notes["status"] == "passed"
    assert without_notes["checks"] == review["checks"]
    assert without_notes["source_qualification_granted"] is False
    assert without_notes["trade_authorized"] is False


def test_note_channel_cannot_declare_a_changed_fact_or_authority_as_harmless():
    req=request();raw=response(req)
    raw['notes']=[{'kind':'judgment_uncertainty','claim_quote':'HOLD, volume increased.',
        'basis_refs':[{'source_id':'market','quote':'RVOL 0.71'}],'explanation':'Synthetic invalid note.',
        'changes_asserted_fact':True,'changes_evidence_independence':False,'changes_user_authority':False}]
    assert parse_review(json.dumps(raw),req)['status']=='invalid_response'


def test_account_and_scenario_witnesses_bind_to_separate_original_fields():
    from openinvest.core.committee.reasoning_quality import proposal_sources

    proposal = {"fields": {"alternatives": [{"assumptions": "本月用户没有用款需求。"}],
                           "risk_review_plan": {"conditions": [
                               {"metric": "bank_bid", "unit": "CNY/g", "op": "<", "value": 712}]},
                           "scenario_analysis": [{"currency": "CNY", "unit": "g", "target_price": 700}]},
                "memo": "市场可能继续下跌。"}
    sources = proposal_sources({"position_facts": {"symbol": "BOT-CNY-GOLD",
        "future_cash_need": {"value": 500, "currency": "CNY", "unit": "CNY", "status": "qualified",
                             "scope": "本月", "visible_at": "2026-11-01T00:00:00Z", "source_ref": "declared:need"}}}, {})
    req = make_request(sources=sources, proposal=proposal)
    need = req["sources"]["account.future_cash_need"]
    assert need["evidence_class"] == "account_fact"
    assert need["dimensions"]["currency"] == "CNY"
    assert need["dimensions"]["available_at"] == "2026-11-01T00:00:00Z"
    assert req["sources"]["account.loss_budget"]["value"]["status"] == "unknown"
    assert req["sources"]["scenario_analysis.0"]["evidence_class"] == "model_assumption"
    condition = req["sources"]["risk_review_plan.conditions.0"]
    assert condition["evidence_class"] == "research_plan" and condition["dimensions"]["side"] == "bank_bid"
    assert condition["dimensions"]["observed_at"] is None
    claim = proposal["fields"]["alternatives"][0]["assumptions"]
    proof = '"value": 500'
    report = parse_review(json.dumps(response(req, [{"code": "invented_user_constraint", "blocking": True,
        "assertion_scope": "constraint_authority", "claim_quote": claim,
        "basis_refs": [{"source_id": "account.future_cash_need", "quote": proof}]}])), req)
    assert report["status"] == "failed"
    witness, = report["issue_bindings"]
    assert witness["claim_path"] == "proposal.fields.alternatives.0.assumptions"
    assert claim[witness["claim_start"]:witness["claim_end"]] == claim
    ref, = witness["basis"]
    assert need["text"][ref["source_start"]:ref["source_end"]] == proof


def test_json_serialization_artifacts_cannot_supply_a_proposal_quote():
    req = request()
    issue = {"code": "source_misquotation", "blocking": True, "claim_quote": '", "wire": "',
             "basis_refs": [{"source_id": "market", "quote": "RVOL 0.71"}]}
    assert parse_review(json.dumps(response(req, [issue])), req)["error"] == "review_claim_reference"


def test_zero_position_and_cash_cover_only_the_named_product_currency_and_ledger():
    from openinvest.core.committee.account_claims import unsupported_account_claims

    zero = {"status": "verified_zero", "value": 0, "source_ref": "ledger:sample"}
    account = {"ledger_domain": "client_reported", "symbol": "AAPL", "quantity": {**zero, "product": "AAPL"},
               "cash": {"USD": zero, "CNY": {**zero, "status": "qualified", "value": 10}}}
    for text in ("用户未持有该标的。", "用户未持有 AAPL。", "账户USD现金为零。"):
        assert unsupported_account_claims(text, {}, account) == []
    for text, field in (("用户没有持仓。", "quantity"), ("用户未持有该标的 NVDA。", "quantity"),
                        ("账户现金为零。", "cash"), ("账户CNY现金为零。", "cash"),
                        ("账户USD现金为零且CNY也为零。", "cash"), ("账户估值为零。", "valuation")):
        assert [e["field"] for e in unsupported_account_claims(text, {}, account)] == [field]
    paper = {**account, "ledger_domain": "paper_simulation"}
    assert unsupported_account_claims("纸面账户USD现金为零。", {}, paper) == []
    assert unsupported_account_claims("账户USD现金为零。", {}, paper)[0]["field"] == "cash"


@pytest.mark.parametrize("memo", [
    "用户无持仓数据。", "无现金需求信息。", "目前没有流动性需求被提供。",
    "不能反推用户可承受亏损或仓位上限。", "公司的资金需求并不能证明用户能承受进一步亏损。",
    "The company has no cash needs. We need to confirm whether the user can bear this loss.",
    "如果用户没有用款需求，再评估持有。", "资产流动性充足，个人用款日程待确认。",
])
def test_evidence_gaps_and_public_conditions_do_not_assign_private_values(memo):
    from openinvest.core.committee.account_claims import unsupported_account_claims
    assert unsupported_account_claims(memo, {}, {}) == []


def test_late_account_declaration_cannot_support_a_review_or_reach_the_verifier():
    from openinvest.core.committee.reasoning_quality import proposal_sources
    from openinvest.core.evidence_eligibility import digest

    snapshot = {"symbol": "TEST", "future_cash_need": {"value": 918273.0, "currency": "CNY", "status": "qualified",
                "scope": "December", "source_ref": "late-declaration", "visible_at": "2027-01-01T00:00:00Z"}}
    snapshot["position_ref"] = digest(snapshot)
    sources = proposal_sources({"analysis_as_of": "2026-12-01T00:00:00Z", "position_facts": snapshot}, {})
    assert sources["account.future_cash_need"]["value"]["status"] == "unknown"
    req = make_request(sources=sources, proposal={"fields": {}, "memo": "The user has no cash needs."})
    assert "918273" not in json.dumps(req)
    errors = req["sources"]["scenario_math"]["value"]["errors"]
    assert [(err["field"], err["source_id"]) for err in errors] == [("future_cash_need", "account.future_cash_need")]
    assert snapshot["future_cash_need"]["value"] == 918273.0


def test_verifier_witness_offset_selects_the_quoted_posting():
    from openinvest.core.committee.reasoning_quality import proposal_sources

    quote = "bank bid 700.0 CNY/g"
    line = "2026-11-09T10:00:00+08:00 | bank bid 700.0 CNY/g | bank ask 702.0 CNY/g"
    tape = line + "\n" + line.replace("10:00:00", "11:00:00")
    req = make_request(sources=proposal_sources({"market_data": tape}, {}),
                       proposal={"memo": "The second bank bid was higher."})
    start = tape.rindex(quote)
    issue = {"code": "source_misquotation", "blocking": True, "claim_quote": req["proposal"]["memo"],
             "basis_refs": [{"source_id": "market", "quote": quote, "source_start": start}]}
    result = parse_review(json.dumps(response(req, [issue])), req)
    assert result["issue_bindings"][0]["basis"][0]["dimensions"]["observed_at"] == "2026-11-09T11:00:00+08:00"
    issue["basis_refs"][0]["source_start"] += 1
    assert parse_review(json.dumps(response(req, [issue])), req)["error"] == "review_basis_reference"
