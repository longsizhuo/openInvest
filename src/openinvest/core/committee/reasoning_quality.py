"""Bounded reasoning checks, separate from sources, outcomes and trade authority."""
from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any

from openinvest.core.committee.cio_parse import proposal_text_fields

from openinvest.core.evidence_eligibility import digest

POLICY="cio_reasoning_quality_v6"
REVIEW_SCHEMA_VERSION = 5
CHECKS={"source_attribution","time_and_units","arithmetic","internal_consistency",
        "constraint_authority","exit_purpose","probability_event_definition"}
CODES={"source_misquotation","unsupported_case_fact","arithmetic_or_unit_error","internal_contradiction",
       "invented_user_constraint","risk_exit_mixed_with_tactical","terminal_as_first_touch","analysis_contract_missing"}
EXIT_INTENTS = {
    "REDUCE_RISK": "risk_reduction",
    "THESIS_EXIT": "thesis_invalidated",
    "TACTICAL_REENTRY": "tactical_reentry",
    "LIQUIDITY_EXIT": "liquidity_need",
}
ASSERTION_SCOPES={'observed_case_fact','account_measurement','constraint_authority',
                  'evidence_independence','formal_event_relation','protocol_structure'}
_RISK_PLAN_CHECKS = {"source_attribution", "time_and_units", "trigger_semantics", "constraint_authority"}
_RISK_SCOPE_KEYS = {"symbol", "context_id", "risk_plan_sha256", "market_sha256", "position_ref", "analysis_as_of"}
_BANK_GOLD = "BOT-CNY-GOLD"

SYSTEM_PROMPT="""You check the supplied proposal for bounded reasoning defects. You do not select an investment action,
rewrite the proposal, predict returns, infer the user's loss tolerance from cash, or treat model agreement as independent evidence.
Correct HOLD may pass. Unknown loss tolerance only forbids claiming it is known; it requires no particular action.
Use account.cash (or its currency-specific source), account.future_cash_need, account.loss_budget, account.quantity and account.valuation separately. A sourced verified_zero is zero in its stated unit and scope. A sourced explicitly_absent records an explicit declaration in its stated scope. Unknown covers missing or unqualified evidence and cannot establish either. A loss budget is an amount with a scope; a scenario loss describes a hypothetical price move. Market liquidity cannot establish the user's payment schedule. Reject only the unsupported personal premise, quoting that premise and the matching field from the supplied account evidence. Preserve the supported market view and its counterevidence. A conditional example that awaits user confirmation is distinct from using an assumption about the user to justify today's decision.
For a disputed number, use the source ID and verbatim text together. Check product, currency, unit, side, observation time, availability and sampling granularity before claiming an observed fact. A model assumption or research plan may establish what was proposed. Its conditions establish neither account facts nor a market observation.
Unknown first-touch probability permits an explicitly conditional tactical plan. Risk reduction need not promise a lower repurchase.
Review each exit alternative against its own stated purpose, support and counterevidence. Only tactical reentry relies on a repurchase path. A terminal price direction, touching a level before expiry, and clearing a cost-inclusive break-even level are separate events. Check each claimed event against its own horizon, price side and comparison. The chosen exit can differ from the terminal market forecast.
Model-proposed levels are not existing user stop rules. Missing a stop does not establish that holding is safe.
Separate market/account observations from analyst interpretations and generated review plans. Quote existence does not prove truth.
Use the prior_decision source to explain continuity in reasoning. Support current market facts, account facts, executions and authority with their respective current sources.
Check factual claims about native review conditions against review_plan_math when supplied. An implied ask condition adds no independent confirmation. A midpoint alone does not establish bid recovery. The derived pre-fee ask bound describes the proposed conditions, not a quote or a forecast.
Check claims about previous Bank of Taiwan plan events against the exact plan's bank_plan_event_status in model_plans (use state and trigger_observation on older inputs). Active or expired with no verified trigger does not support saying a trigger was recorded; a verified live-posting trigger must not be described as untriggered or as research-only. An archival research trigger establishes only the replay event. Neither type establishes a delivery or a trade. Apply this to claims in change_reason as well as the memo. The absence of a verified trigger or receipt does not invalidate new market observations or prevent the CIO from changing its recommendation.
If holder_direction.basis is market_only_for_holder, require the actual chosen action and its support/counter citation IDs to follow from supplied public evidence conditional on holding alone. An unverified portfolio weight, cost basis, cash need, loss budget or authority used as a premise is a blocking constraint_authority defect. Check this explicitly in source_attribution and constraint_authority.
If holder_direction.basis is bank_entry_cost, the action must be BUY or ACCUMULATE with public market support and substantive counterevidence independent of the lower book-cost comparison. The typed position must provide the source-qualified Bank of Taiwan CNY/g holding and bank_entry_cost with pre_fee_relation=below, bound to the market reference. The actual all-in cost per gram must remain below the recorded book cost. Treat unknown extra fees or next quotes as conditional. A below-cost posted ask neither establishes an expected return nor permits sizing an order.
Separate market direction/evidence from account suitability, execution readiness and the chosen action. A valid positive market assessment may coexist with zero executable allocation.
For ADD versus HOLD, check the stated objective and the time and sides of any cost comparison. A historical average entry cost measures whether the average can fall, not whether an addition can earn a prospective net return. A past move smaller than the spread cannot prove the future return is too small. A claim of a guaranteed fill or bid-side exit from a midpoint or an unverified channel is unsupported. Do not flag a reasonable HOLD or ADD solely because the underlying forecast is debatable.
Compare ADD, HOLD and the selected exit over the same stated horizon. For a LIQUIDITY_EXIT, verify the positive source-qualified account.future_cash_need from constraint_refs; public market quotes cannot establish the cash need. In a qualified low price range or when a qualified medium-term median is positive, check the selected alternative's regret_horizon, opportunity_cost.versus, distinct consequences on_recovery/on_failure and cited support. For HOLD, require the specific observed fact that argues against a first tranche and the upside that waiting would forgo on a recovery at that horizon. For ADD examine a failed rebound; for a reduction examine the recovery forgone versus the downside avoided. A bare appeal to near-term uncertainty or an unrelated citation does not supply the required countercase. Flag a missing required comparison as analysis_contract_missing (protocol_structure), using the supplied allocation_review source as the contract basis. Leave the investment judgment to the CIO.
A five-session round-trip comparison applies to that short exit horizon. It cannot veto a staged medium-term allocation by itself. Keep actual spreads, fees and downside exposure in the medium-horizon comparison. A positive historical median is a conditional scenario, not a guaranteed payoff or permission to trade.
For a next_bank_posting opportunity plan, distinguish what warrants a new analysis from what warrants changing direction. The next qualified two-sided Bank of Taiwan quote can resolve a concrete question about adding, holding, or reducing even when further evidence is needed to change direction. A level needed before a review is worthwhile belongs in a regular plan. Any successor to a triggered posting plan must identify what new evidence justifies another review.
For reassessment_plan, verify that the proposed BUY, ACCUMULATE, TRIM, or SELL depends on rechecking a named premise at the first new qualified two-sided Bank of Taiwan posting before it can be used as active advice. Both confirmation and failure warrant the new analysis. It is a one-time review and must not use or replace the ordinary opportunity or risk plan as a substitute. Do not infer a fill, future direction, or trading permission from a review condition.
When a sell-and-repurchase scenario uses a bank bid for the sale and a bank ask for the later purchase, both quoted price sides already incorporate the spread. Only charges outside those postings are separate. Unknown future sides or charges leave the exact net proceeds unknown.
No qualified historical forecast or first-touch probability is not itself evidence against ADD or in favor of HOLD. Unknown user loss tolerance forbids inventing tolerance; it does not determine market risk or direction.
Applicability is different from preference. Assess the supplied support and counterevidence, not whether the selected action meets a trading quota.
Market risk needs a stated baseline and horizon. Normal asset volatility and a distant historical drawdown alone do not prove a current risk increase; cash alone does not prove ordinary market risk.
A TIP ETF price change is not an observed real-yield change, including when an inverse relationship is asserted. Only supplied actual yield data can establish that fact.
For financial scenarios, current-mark-to-scenario value change, cost-based unrealized PnL and realized-PnL increments have different baselines.
A no-trade realized increment of zero does not mean a zero change in current market value. Historical realized totals require execution history.
A single target price cannot establish maximum drawdown, a worst-loss bound or a forecast probability.
Use supplied typed position qualification and backend scenario calculations; unknown quantity, mark or cost is not zero.
Legacy freeform stress-loss amounts are not verified financial facts. The backend scenario contract is independently enforced even if your review passes.
You are a factual verifier, not a second investment voter. Check falsifiable supplied facts, arithmetic, units/times, authority, evidence independence and formal event relations. You cannot veto a market opinion because its forecast, payoff preference, evidence weighting or position-sizing preference lacks empirical proof.
Market direction, qualitative upside/downside or odds, 'small/significant' assessments without a supplied measurement standard, and uncertainty-based confidence/sizing are judgments. Their uncertainty or unclear scope may be documented in optional judgment_uncertainty notes. Missing a qualified historical forecast can limit subjective confidence without being an adverse observed market fact. A disagreement about that weighting is not a factual contradiction.
An opinion can contain a hard factual defect, but identify the distinct falsifiable premise: a fabricated measured value or calibrated probability, an actual quoted-input mismatch, wrong financial formula/unit/time, invented user authority or falsely independent evidence. Mere absence of proof for a forward market opinion is not such a premise. Do not invent a significance threshold or denominator to turn a judgment into an arithmetic error.
Do not reject an unprofitable judgment just because later prices are known to you; use only the supplied sources and as-of context.
Terminal-return and first-touch events differ. Valid event inclusion bounds are allowed, but cannot imply an execution guarantee.
Separate defects from notes. A hard issue needs a concrete, falsifiable factual discrepancy, authority mismatch or formal event/calculation error. A concrete financial arithmetic or authority defect remains an issue even when the selected action happens to be reasonable. A contestable premise about future market attractiveness is not a formal event or factual error.
Editorial attribution precision or judgment uncertainty that introduces no new asserted fact, independence or authority belongs in notes, not in a defect code. Missing forecast probabilities are unknown, not evidence of unfavorable odds; a categorical contrary assertion is still a defect.
Qualitative market-regime labels such as risk_on and risk_off are interpretations, not measured indices. When the label is correctly present in the supplied analyst opinion, the underlying observations are unchanged, and no independent confirmation is claimed, loose attribution that groups that label with observations is an editorial note. Apply this equally to positive and negative labels. This does not excuse misquoting the analyst's actual label, inventing a measured index or yield, changing measured values/units/times, converting TIP returns into observed yields, or counting the opinion as another independent observation.
Validated market citations only establish that a quotation occurs in the supplied market/macro/reported-event text. Preserve its source kind: a normalized report is not verified truth. Such citations cannot establish an account balance, native position quotation, PnL, user permission or independent evidence. Compare assertions to the source and backend citation binding; do not treat a copied monetary market quotation as personal account arithmetic.
In a proposal citation, check the bound excerpt and source-derived dimensions in scenario_math. The CIO supplies the quote, source and citation IDs. Chronos-Bolt's descriptive band and the FinBERT reaction analysis are model assessments. They can be described with their own scope and limitations. They establish neither measured prices nor a qualified direction, first-touch probability, allocation or permission.
notes is an array of optional {kind, claim_quote, basis_refs, explanation, changes_asserted_fact, changes_evidence_independence, changes_user_authority}. kind is editorial_attribution or judgment_uncertainty; all three changes flags must be false. For each note, copy a contiguous verbatim claim_quote from the proposal and copy each basis quote verbatim from its named source. Do not paraphrase, translate, change punctuation, or join excerpts. Omit any optional note whose claim or basis quotes cannot be bound exactly. Return notes: [] if none qualify. This does not waive any required check or issue evidence, and notes cannot downgrade an actual error.
Return one JSON object with request_sha256, checks, issues, notes and optionally risk_plan_attestation. Echo the supplied request_sha256.
checks is an object containing every supplied check name once, with passed, warning, not_applicable or failed as value.
issues is an array. Each issue has code, blocking (boolean), claim_quote (exact nonempty quote from the proposal),
basis_refs (array of {source_id, quote}, with exact source quotes and optional zero-based source_start to identify a repeated excerpt), and explanation. Use only the supplied issue codes.
Every issue also requires assertion_scope from the supplied factual_assertion_scopes and factual_delta with exactly asserted_fact_quote, source_id, source_fact_quote, contradiction. asserted_fact_quote must be an exact nonempty subquote of claim_quote; source_fact_quote must occur exactly in the named supplied source and one basis_refs quote. contradiction must identify the concrete factual difference or formal rule/authority mismatch, not simply a debatable judgment or insufficient forecast evidence. If there is no factual defect, an optional note may record judgment or editorial uncertainty under the rules above. These scope labels are not self-certification: all quoted bindings and backend contracts remain independently checked.
Copy the shortest complete assertion from an original proposal field, memo or wire. Copy a contiguous witness from the named source's text, including its original punctuation; put your interpretation in contradiction. Do not quote a JSON key or join words from different fields as the assertion.
An absent source can instead reference a supplied structured not_provided source; never invent an absence quote.
No issue may recommend BUY/SELL or criticize insufficient trading activity. A blocking issue needs an actual material defect.
If risk_plan_scope is supplied and the only blocking defect is an opportunity review condition contradicted by its plan math, you may positively attest the independent downside risk review plan in the same response. Include risk_plan_attestation with status="passed", the exact context_id and risk_plan_sha256 from risk_plan_scope, checks with source_attribution, time_and_units, trigger_semantics and constraint_authority each marked "passed", and basis_refs with exact public market quotes supporting the risk condition. Omit the attestation if the risk plan depends on the faulty condition, if any shared source or authority is uncertain, or if the risk plan itself needs review. This attests a review-only trigger and does not change the overall checks, findings or failure.
No blocking issues means the limited checks found no blocking issue; this does not approve sources, trading or learning eligibility.
"""


def _risk_plan_scope(sources, fields):
    risk = fields.get("risk_review_plan")
    if not isinstance(risk, dict) or not isinstance(risk.get("change_reason"), str) or not risk["change_reason"].strip():
        return None
    from openinvest.services.review_plans import validate_plan
    from openinvest.utils.market_observation import utc_time

    position = (sources.get("position") or {}).get("value")
    context_id = (sources.get("analysis_context") or {}).get("value")
    as_of = utc_time((sources.get("as_of") or {}).get("text"))
    market = sources.get("market") or {}
    market_text = market.get("text")
    if (not isinstance(position, dict) or position.get("symbol") != _BANK_GOLD
            or not isinstance(context_id, str) or not re.fullmatch(r"[a-f0-9]{32}", context_id)
            or as_of is None or market.get("kind") != "market_input"
            or not isinstance(market_text, str) or not market_text.strip()):
        return None
    position_ref = position.get("position_ref")
    market_hash = sha256(market_text.encode()).hexdigest()
    if (position_ref != digest({key: value for key, value in position.items() if key != "position_ref"})
            or market.get("source_sha256") != market_hash):
        return None
    try:
        spec = validate_plan(risk, as_of, _BANK_GOLD, purpose="risk")
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    if (spec["logic"] != "all" or not any(row["metric"] == "bank_bid" for row in spec["conditions"])
            or any(row["metric"] not in {"bank_bid", "quote_price", "price_cny_per_gram"}
                   or row["op"] not in ("<", "<=") or row["value"] <= 0 for row in spec["conditions"])):
        return None
    return {"symbol": _BANK_GOLD, "context_id": context_id, "risk_plan_sha256": digest(risk),
            "market_sha256": market_hash, "position_ref": position_ref, "analysis_as_of": as_of.isoformat()}


def _risk_market_basis(refs, sources, context_id):
    from openinvest.core.committee.scenarios import validate_market_citations

    if (not isinstance(refs, list) or not refs or any(
            not isinstance(ref, dict) or set(ref) != {"source_id", "quote"}
            or ref["source_id"] != "market" or not isinstance(ref["quote"], str) for ref in refs)):
        return False
    citations = [{"citation_id": f"risk{i}", "source_id": "market", "source_quote": ref["quote"]}
                 for i, ref in enumerate(refs)]
    return validate_market_citations(citations, market_sources=sources, context_id=context_id)["status"] == "bound"


def _opportunity_math_isolated(request, checks, issues):
    from openinvest.services.review_plans import bank_opportunity_price_constraints

    proposal = request["proposal"]
    fields = proposal.get("fields") or {}
    opportunity = fields.get("review_plan")
    if not isinstance(opportunity, dict):
        return False
    change_reason = opportunity.get("change_reason")
    math = bank_opportunity_price_constraints(opportunity)
    source = request["sources"].get("review_plan_math") or {}
    implied = (math or {}).get("ask_lower_conditions_implied_by_bid_or_midpoint")
    if (not isinstance(change_reason, str) or not implied or source.get("value") != math
            or source.get("kind") != "condition_implications_not_quote_or_forecast"
            or not issues or any(
                status in ("failed", "warning") and check not in {"arithmetic", "internal_consistency"}
                for check, status in checks.items())):
        return False
    proof = '"ask_lower_conditions_implied_by_bid_or_midpoint": ' + json.dumps(implied)
    other_fields = list(proposal_text_fields({key: value for key, value in fields.items() if key != "review_plan"}, "fields"))
    memo = str(proposal.get("memo") or "")
    for issue in issues:
        delta = issue.get("factual_delta") or {}
        asserted = delta.get("asserted_fact_quote")
        if (issue.get("code") not in {"internal_contradiction", "arithmetic_or_unit_error"}
                or issue.get("assertion_scope") != "formal_event_relation"
                or issue["claim_quote"] not in change_reason
                or not asserted or any(asserted in text for _, text in other_fields) or asserted in memo
                or delta.get("source_id") != "review_plan_math" or delta.get("source_fact_quote") != proof):
            return False
    return True


def _risk_attestation(raw, request, checks, issues):
    if (not isinstance(request.get("risk_plan_scope"), dict) or not isinstance(raw, dict)
            or set(raw) != {"status", "context_id", "risk_plan_sha256", "checks", "basis_refs"}
            or raw["status"] != "passed" or raw["checks"] != dict.fromkeys(_RISK_PLAN_CHECKS, "passed")):
        return None
    sources = request["sources"]
    scope = _risk_plan_scope(sources, request["proposal"].get("fields") or {})
    if (scope is None or request.get("risk_plan_scope") != scope
            or any(raw[key] != scope[key] for key in ("context_id", "risk_plan_sha256"))
            or request["request_sha256"] != digest({k: v for k, v in request.items() if k != "request_sha256"})
            or (sources.get("scenario_math") or {}).get("value", {}).get("errors")
            or not _opportunity_math_isolated(request, checks, issues)
            or not _risk_market_basis(raw["basis_refs"], sources, scope["context_id"])):
        return None
    return {"status": "passed", **scope, "request_sha256": request["request_sha256"], "basis_refs": raw["basis_refs"]}


def risk_plan_review_candidate(verdict):
    """Identify a parsed risk-only attestation for a globally failed review."""
    raw = verdict.get("_raw_proposal")
    review = verdict.get("reasoning_review")
    if not isinstance(raw, dict) or not isinstance(review, dict):
        return False
    plan = raw.get("risk_review_plan")
    attestation = review.get("risk_plan_attestation")
    request_hash = review.get("request_sha256")
    if (verdict.get("decision_status") != "REVIEW_REQUIRED"
            or verdict.get("qualification_reason") != "reasoning_failed" or verdict.get("alloc_cny") != 0
            or review.get("status") != "failed" or review.get("policy") != POLICY
            or not isinstance(plan, dict) or plan != verdict.get("risk_review_plan")
            or not isinstance(attestation, dict)
            or set(attestation) != _RISK_SCOPE_KEYS | {"status", "request_sha256", "basis_refs"}
            or attestation["status"] != "passed" or attestation["symbol"] != _BANK_GOLD
            or not isinstance(request_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", request_hash)
            or attestation["request_sha256"] != request_hash
            or not isinstance(attestation["basis_refs"], list) or not attestation["basis_refs"]):
        return False
    try:
        return attestation["risk_plan_sha256"] == digest(plan)
    except (TypeError, ValueError):
        return False


def risk_plan_review_qualified(verdict, context):
    """Rebind the risk-only attestation to the caller's sealed context payload."""
    from openinvest.core.committee.scenarios import market_citation_catalog

    if not isinstance(context, dict) or context.get("symbol") != _BANK_GOLD or not risk_plan_review_candidate(verdict):
        return False
    attestation = verdict["reasoning_review"]["risk_plan_attestation"]
    inputs = context.get("inputs") or {}
    sources = market_citation_catalog(inputs)
    sources["analysis_context"] = {"value": context.get("context_id")}
    sources["position"] = {"value": inputs.get("position_facts")}
    sources["as_of"] = {"text": inputs.get("analysis_as_of") or context.get("prepared_at")}
    expected = _risk_plan_scope(sources, verdict["_raw_proposal"])
    return (expected is not None and expected == {key: attestation[key] for key in _RISK_SCOPE_KEYS}
            and _risk_market_basis(attestation["basis_refs"], sources, attestation["context_id"]))


def _scoped_source(evidence_class, kind, value, *, text=None, product=None, currency=None, unit=None,
                   side=None, observed_at=None, available_at=None, granularity=None):
    return {"kind": kind, "evidence_class": evidence_class, "value": value,
            "text": text if text is not None else json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False),
            "dimensions": {"product": product, "currency": currency, "unit": unit, "side": side,
                           "observed_at": observed_at, "available_at": available_at, "sampling_granularity": granularity}}


def _account_sources(position):
    snapshot = position or {}
    balances = snapshot.get("cash") or {}
    ledger_domain = snapshot.get("ledger_domain") or "unknown"
    sources = {"account.cash": _scoped_source("account_fact", "balances_by_currency",
                [f"account.cash.{ccy}" for ccy in balances], text=None if balances else "unknown")}
    sources["account.cash"]["ledger_domain"] = ledger_domain
    facts = {name: snapshot.get(name) for name in ("future_cash_need", "loss_budget", "quantity", "valuation")}
    facts.update({f"cash.{currency}": fact for currency, fact in balances.items()})
    for field, fact in facts.items():
        # A legacy sealed position may predate any of these fields.
        fact = fact or {"status": "unknown", "value": None, "source_ref": None}
        sources["account." + field] = _scoped_source("account_fact", "field_qualified_account_evidence", fact,
            product=fact.get("product"), currency=fact.get("currency"), unit=fact.get("unit"),
            observed_at=fact.get("as_of"), available_at=fact.get("visible_at"), granularity=fact.get("granularity"))
        if field not in ("future_cash_need", "loss_budget"):
            sources["account." + field]["ledger_domain"] = ledger_domain
    return sources


def _proposal_condition_sources(fields, product):
    """Give every proposed price and review threshold its own address and measurement basis."""
    sources = {}
    scenarios = fields.get("scenario_analysis")
    for index, scenario in enumerate(scenarios if isinstance(scenarios, list) else []):
        if isinstance(scenario, dict):
            sources[f"scenario_analysis.{index}"] = _scoped_source("model_assumption", "hypothetical_scenario", scenario,
                product=product, currency=scenario.get("currency"), unit=scenario.get("unit"), granularity="point_scenario")
    for name in ("review_plan", "risk_review_plan", "reassessment_plan"):
        plan = fields.get(name)
        if not isinstance(plan, dict) or not isinstance(plan.get("conditions"), list):
            continue
        for index, condition in enumerate(plan["conditions"]):
            if not isinstance(condition, dict):
                continue
            metric, unit = condition.get("metric"), condition.get("unit")
            currency = unit.split("/")[0] if isinstance(unit, str) and re.fullmatch(r"[A-Z]{3}/.+", unit) else None
            side = metric if metric in ("bank_bid", "bank_ask") else None
            sources[f"{name}.conditions.{index}"] = _scoped_source("research_plan", "proposed_review_condition", condition,
                product=product, currency=currency, unit=unit, side=side, granularity="review_condition")
    return sources


def make_request(*,sources:dict,proposal:dict,model:str="unknown") -> dict:
    from openinvest.core.decision_evidence import _plain
    from pathlib import Path
    import hashlib
    from openinvest.utils.llm import get_llm_config_safe,committee_role_thinking,verifier_generation_limits
    proposal=_plain(proposal)
    sources=dict(sources)
    position=(sources.get('position') or {}).get('value')
    fields = proposal.get("fields") or {}
    product = (position or {}).get("symbol")
    sources.update(_proposal_condition_sources(fields, product))
    if 'position' in sources:
        from openinvest.core.committee.scenarios import validate_scenarios
        from openinvest.services.position_facts import position_inputs_at
        cutoff = (sources.get("as_of") or {}).get("text")
        scenarios=fields.get('scenario_analysis')
        if fields.get('_scenario_analysis_error'):scenarios={'parse_error':fields['_scenario_analysis_error']}
        calculation=validate_scenarios(position,scenarios,memo=proposal.get('memo',''),
            context_id=(sources.get('analysis_context') or {}).get('value'),fields=fields,
            market_reference=(sources.get('market_reference') or {}).get('value'),market_sources=sources,
            analysis_as_of=cutoff)
        visible_position = position_inputs_at(position, cutoff)
        if visible_position != position:
            sources["position"] = {**sources["position"], "value": visible_position,
                                   "text": json.dumps(visible_position, ensure_ascii=False, sort_keys=True)}
        sources['scenario_math'] = _scoped_source("model_assumption", "conditional_backend_arithmetic_not_forecast_or_permission",
                                                  calculation, product=product, granularity="point_scenario")
        from openinvest.services.review_plans import _BANK_GOLD_SYMBOL, bank_opportunity_price_constraints
        if isinstance(position, dict) and position.get("symbol") == _BANK_GOLD_SYMBOL:
            bounds = bank_opportunity_price_constraints(fields.get("review_plan"))
            if bounds is not None:
                sources["review_plan_math"] = _scoped_source("research_plan", "condition_implications_not_quote_or_forecast",
                    bounds, product=product, currency="CNY", unit="CNY/g", granularity="review_condition")
    _,endpoint,runtime_model,provider=get_llm_config_safe()
    packet={"policy":POLICY,"sources":sources,"proposal":proposal,"verifier_model":model,
            "verifier_contract":{"system_prompt_sha256":hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
                "implementation_sha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "schema_version":REVIEW_SCHEMA_VERSION,**verifier_generation_limits(),"provider":provider,"runtime_model":runtime_model,
                "endpoint_sha256":hashlib.sha256(str(endpoint).encode()).hexdigest(),
                "temperature":0.0,"thinking":committee_role_thinking("reasoning_verifier"),"response_format":{"type":"json_object"}},
            "required_checks":sorted(CHECKS),"issue_codes":sorted(CODES),
            "factual_assertion_scopes":sorted(ASSERTION_SCOPES),
            "proposal_statement_scopes":{
                "market_assessment":"model_market_judgment_with_separately_checkable_factual_premises",
                "alternatives":"model_option_evaluation_not_measured_payoff_or_user_authority",
                "memo":"model_analysis_not_a_source_of_observed_facts",
                "scenario_analysis":"conditional_hypotheses_with_backend_financial_arithmetic",
                "market_citations":"quotation_existence_not_truth_or_account_authority"}}
    scope = _risk_plan_scope(sources, proposal.get("fields") or {})
    if scope is not None and not (sources.get("scenario_math") or {}).get("value", {}).get("errors"):
        packet["risk_plan_scope"] = scope
    return {**packet,"request_sha256":digest(packet)}


def proposal_sources(facts:dict,sections:dict) -> dict:
    """Keep generated plans and analyst judgments out of user/market authority."""
    from openinvest.core.committee.evidence import (
        allocation_review, descriptive_risk_context, execution_constraints_context, news_reaction_context, research_context,
    )
    from openinvest.core.committee.scenarios import market_citation_catalog, visible_market_reference
    from openinvest.services.position_facts import position_inputs_at
    cutoff = facts.get("analysis_as_of") or facts.get("prepared_at")
    sources={name:{'kind':kind,'text':'not_provided'} for name,kind in (
        ('market','market_input'),('macro','macro_input'),('events','normalized_reports_not_verified_truth'))}
    sources.update(market_citation_catalog(facts))
    if comparison := allocation_review(facts.get("symbol"), facts.get("low_price"), facts.get("research_view")):
        sources["allocation_review"] = _scoped_source("protocol_structure", "medium_horizon_opportunity_cost_required",
                                                    comparison)
    if research := research_context(facts.get("research_view")):
        sources["research"] = {"kind": "qualified_public_research_parameters", "text": research}
    if risk := descriptive_risk_context(facts.get("research_view")):
        sources["descriptive_risk"] = _scoped_source(
            "model_assumption", "read_only_closing_return_interval", facts["research_view"]["descriptive_risk"], text=risk,
        )
    if reaction := news_reaction_context(facts.get("news_reaction")):
        sources["news_reaction"] = _scoped_source(
            "model_assumption", "news_reaction_interpretation", facts["news_reaction"], text=reaction,
        )
    for name,key,kind in [("regime","regime_brief","rule_classification_and_historical_reference"),
                          ("terminal","path_reference","terminal_statistics_not_first_touch"),
                          ("valuation","valuation_brief","valuation_input"),("sentiment","sentiment_brief","sentiment_input")]:
        value=str(facts.get(key) or "")
        if name in ("regime","terminal"):
            from openinvest.core.committee.evidence import historical_reference_context
            value=historical_reference_context(value,qualification=facts.get("historical_qualification"),
                kind="regime" if name=="regime" else "path")
        sources[name]={"kind":kind,"text":value or "not_provided"}
    reference = visible_market_reference(facts.get("market_reference"), cutoff, facts.get("native_bank_quote"))
    sources['market_reference']={'kind':'market_snapshot_not_native_position_quote','value':reference,
        'text':json.dumps(reference,ensure_ascii=False,sort_keys=True) if reference else 'not_provided'}
    position=facts.get('position_facts')
    visible_position = position_inputs_at(position, cutoff)
    sources['position']={'kind':'sealed_position_for_scenario_binding',
        'value':position,'text':json.dumps(visible_position,ensure_ascii=False,sort_keys=True) if position else 'not_provided'}
    sources.update(_account_sources(visible_position))
    sources['analysis_context']={'kind':'context_identity','value':facts.get('context_id'),
        'text':str(facts.get('context_id') or 'not_provided')}
    if facts.get("named_gold_close") is not None:
        from openinvest.services.gold_named_review import validate_named_gold_close
        observed = validate_named_gold_close(facts["named_gold_close"], as_of=facts.get("analysis_as_of"))
        if observed is not None:
            sources["named_gold_close"] = _scoped_source("public_market", "named_market_close_not_position_quote", observed,
                product=observed.get("symbol"), currency=observed.get("currency"), unit=observed.get("unit"),
                side="close", observed_at=observed.get("observed_at"), available_at=observed.get("received_at"),
                granularity="completed_session_close")
    if facts.get('forecast_evaluation'):
        sources['forecast_evaluation'] = _scoped_source("research_plan", "independently_registered_market_forecast_target",
            facts['forecast_evaluation'], product=(position or {}).get("symbol"), granularity="forecast_target")
    summary_sources = {
        "account": "supplied_account_context_not_assumed_loss_tolerance",
        "model_plans": "generated_review_proposals_not_user_rules",
        "prior_decision": "prior_model_advice_not_current_evidence_or_execution",
    }
    headings = {"=== EXISTING REVIEW PLAN ===": "model_plans", "=== REVIEW PLAN AUDIT ===": "model_plans",
                "=== PREVIOUS COMMITTEE DIRECTION ===": "prior_decision"}
    blocks = {name: [] for name in summary_sources}
    section = "account"
    for line in str(facts.get("portfolio_summary") or "").splitlines(keepends=True):
        heading = headings.get(line.strip())
        if heading is None:
            blocks[section].append(line)
        else:
            section = heading
    product = (position or {}).get("symbol")
    for name, kind in summary_sources.items():
        # The ledger summary is context; only its separately qualified fields certify values.
        evidence_class = {"account": "account_context", "model_plans": "research_plan",
                          "prior_decision": "model_assumption"}[name]
        sources[name] = _scoped_source(evidence_class, kind, None, text="".join(blocks[name]).strip() or "not_provided",
                                       product=product if name != "account" else None)
    sources["constraints"]={"kind":"runtime_effective_constraints","text":execution_constraints_context(facts.get("single_invest_cap"),facts.get("execution_constraint_facts"))}
    sources["as_of"]={"kind":"analysis_clock","text":str(cutoff or "not_provided")}
    sources["first_touch"]={"kind":"quantity_availability","text":"validated_first_touch_probability: not_provided; terminal_return is not first_touch"}
    for name,text in sections.items():
        if name != "CIO":
            sources["analyst_" + name] = _scoped_source("model_assumption", "model_assessment_not_raw_fact_or_user_instruction",
                                                        None, text=str(text), product=product if name != "MACRO" else None)
    return sources


def parse_review(raw:str,request:dict) -> dict:
    policy=request.get('policy',POLICY)
    try:
        def unique_pairs(pairs):
            result={}
            for key,value in pairs:
                if key in result:raise ValueError("duplicate_json_key")
                result[key]=value
            return result
        value=json.loads(raw,object_pairs_hook=unique_pairs,parse_constant=lambda value:(_ for _ in ()).throw(ValueError("nonfinite_json")))
        if (
            not isinstance(value, dict)
            or not {"request_sha256", "checks", "issues"} <= set(value)
            or set(value) - {"request_sha256", "checks", "issues", "notes", "risk_plan_attestation"}
        ):
            raise ValueError("review_schema")
        if value["request_sha256"]!=request["request_sha256"]:raise ValueError("review_binding")
        checks=value["checks"]
        if not isinstance(checks,dict) or set(checks)!=CHECKS or any(status not in ("passed","warning","not_applicable","failed") for status in checks.values()):
            raise ValueError("review_check_coverage")
        issues=value["issues"]
        if not isinstance(issues,list):raise ValueError("review_issues")
        proposal = request["proposal"]
        texts = list(proposal_text_fields(proposal, "proposal"))
        witnesses = []
        for issue in issues:
            if (not isinstance(issue,dict) or issue.get("code") not in CODES or type(issue.get("blocking")) is not bool
                    or not isinstance(issue.get("claim_quote"),str) or not issue["claim_quote"].strip()):
                raise ValueError("review_claim_reference")
            claim = issue["claim_quote"]
            location = next(((path, text.index(claim)) for path, text in texts if claim in text), None)
            if location is None:
                raise ValueError("review_claim_reference")
            claim_path, claim_start = location
            witness = {"claim_path": claim_path, "claim_start": claim_start, "claim_end": claim_start + len(claim),
                       "basis": []}
            refs=issue.get("basis_refs")
            if not isinstance(refs,list) or not refs:raise ValueError("review_basis_reference")
            for ref in refs:
                source=request["sources"].get(ref.get("source_id"))
                quote=ref.get("quote")
                if not source or not isinstance(quote,str) or not quote.strip() or quote not in source["text"]:
                    raise ValueError("review_basis_reference")
                start = ref.get("source_start", source["text"].index(quote))
                if type(start) is not int or start < 0 or not source["text"].startswith(quote, start):
                    raise ValueError("review_basis_reference")
                basis = {"source_id": ref["source_id"], "source_start": start, "source_end": start + len(quote)}
                if source.get("evidence_class") == "public_market":
                    from openinvest.core.committee.scenarios import public_quote_dimensions
                    basis["dimensions"] = source.get("dimensions") or public_quote_dimensions(ref["source_id"], source, quote, start)
                elif "dimensions" in source:
                    basis["dimensions"] = source["dimensions"]
                witness["basis"].append(basis)
            witnesses.append(witness)
            if request.get('policy')==POLICY:
                delta=issue.get('factual_delta')
                if issue.get('assertion_scope') not in ASSERTION_SCOPES or not isinstance(delta,dict) or set(delta)!={
                    'asserted_fact_quote','source_id','source_fact_quote','contradiction'}:
                    raise ValueError('review_factual_scope_or_delta')
                asserted=delta.get('asserted_fact_quote');supported=delta.get('source_fact_quote')
                source=request['sources'].get(delta.get('source_id'))
                if (not isinstance(asserted,str) or not asserted or asserted not in issue['claim_quote']
                        or not source or not isinstance(supported,str) or not supported or supported not in source['text']
                        or not any(ref.get('source_id')==delta['source_id'] and supported in ref['quote'] for ref in refs)
                        or not isinstance(delta.get('contradiction'),str) or not delta['contradiction'].strip()):
                    raise ValueError('review_factual_delta_binding')
        notes=value.get('notes',[])
        if not isinstance(notes,list):raise ValueError('review_notes')
        for note in notes:
            if (not isinstance(note,dict) or note.get('kind') not in {'editorial_attribution','judgment_uncertainty'}
                    or any(note.get(key) is not False for key in ('changes_asserted_fact','changes_evidence_independence','changes_user_authority'))
                    or not isinstance(note.get('claim_quote'),str) or not note['claim_quote']
                    or not any(note['claim_quote'] in text for _, text in texts)
                    or not isinstance(note.get('explanation'),str) or not note['explanation']):
                raise ValueError('review_note_scope')
            if not isinstance(note.get('basis_refs'),list) or not note['basis_refs']:raise ValueError('review_note_basis')
            for ref in note['basis_refs']:
                source=request['sources'].get(ref.get('source_id'));quote=ref.get('quote')
                if not source or not isinstance(quote,str) or not quote or quote not in source['text']:raise ValueError('review_note_basis')
        blocked=any(issue["blocking"] for issue in issues)
        if ("failed" in checks.values())!=blocked:raise ValueError("review_check_issue_mismatch")
        result = {"status":"failed" if blocked else "needs_review" if issues else "passed","policy":policy,"request_sha256":request["request_sha256"],
                "checks":checks,"issues":issues,"issue_bindings":witnesses,"notes":notes,"source_qualification_granted":False,"trade_authorized":False}
        if blocked and policy == POLICY and "risk_plan_attestation" in value:
            attestation = _risk_attestation(value["risk_plan_attestation"], request, checks, issues)
            if attestation is not None:
                result["risk_plan_attestation"] = attestation
        return result
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        return {"status":"invalid_response","policy":policy,"request_sha256":request["request_sha256"],
                "error":str(exc),"source_qualification_granted":False,"trade_authorized":False}


def alternative_contract(proposal:dict, *, schema_version=REVIEW_SCHEMA_VERSION, sources=None) -> dict:
    if type(schema_version) is not int or schema_version not in (2, 3, 4, REVIEW_SCHEMA_VERSION):
        return {"valid":False,"reason":"unsupported_verifier_contract"}
    alternatives=proposal.get("alternatives")
    if not isinstance(alternatives,list):return {"valid":False,"reason":"typed_alternatives_missing"}
    allowed = {"HOLD_EXISTING", "ADD"} | EXIT_INTENTS.keys()
    if any(not isinstance(entry,dict) or not isinstance(entry.get("kind"),str)
           or entry["kind"] not in allowed for entry in alternatives):
        return {"valid":False,"reason":"alternative_kind"}
    kinds=[entry["kind"] for entry in alternatives]
    required = allowed - {"LIQUIDITY_EXIT"}
    if schema_version < 4:
        required.remove("THESIS_EXIT")
    if not required <= set(kinds) or len(kinds) != len(set(kinds)):
        return {"valid":False,"reason":"alternative_coverage_or_duplicates"}
    for entry in alternatives:
        if entry.get("applicability") not in ("applicable","not_applicable","unknown"):
            return {"valid":False,"reason":"alternative_applicability"}
        if schema_version >= 3 and entry.get("market_evaluation") not in (
                "favorable", "unfavorable", "mixed", "unknown"):
            return {"valid":False,"reason":"alternative_market_evaluation","kind":entry["kind"]}
        expected = EXIT_INTENTS.get(entry["kind"])
        if (expected or schema_version >= 4) and entry.get("exit_intent") != expected:
            return {"valid": False, "reason": "alternative_exit_intent", "kind": entry["kind"]}
        if schema_version >= 5 or (expected and schema_version >= 4):
            for key in ("support", "counterevidence"):
                evidence = entry.get(key)
                items = evidence if isinstance(evidence, list) else [evidence]
                if not items or not all(isinstance(item, str) and item.strip() for item in items):
                    return {"valid": False, "reason": "alternative_" + key, "kind": entry["kind"]}
    if schema_version < 4:
        return {"valid": True}

    market = proposal.get("market_assessment")
    if (not isinstance(market, dict)
            or market.get("event") != "terminal_return"
            or market.get("direction") not in ("bullish", "bearish", "uncertain", "unknown")
            or not isinstance(market.get("horizon"), str) or not market["horizon"].strip()):
        return {"valid": False, "reason": "market_forecast_binding"}
    action = proposal.get("verdict")
    if action not in ("BUY", "ACCUMULATE", "HOLD", "TRIM", "SELL", "UNCLEAR"):
        return {"valid": False, "reason": "chosen_action_missing"}
    intent = proposal.get("exit_intent")
    if action in ("TRIM", "SELL"):
        if not any(intent == EXIT_INTENTS[kind] for kind in kinds if kind in EXIT_INTENTS):
            return {"valid": False, "reason": "chosen_exit_intent"}
        if intent == "tactical_reentry":
            if proposal.get("trim_reason") in ("stop_loss", "concentration"):
                return {"valid": False, "reason": "tactical_exit_reason_conflict"}
            if not all(isinstance(proposal.get(key), str) and proposal[key].strip()
                       for key in ("reentry_condition", "expected_path")):
                return {"valid": False, "reason": "tactical_exit_path_missing"}
    elif intent is not None:
        return {"valid": False, "reason": "chosen_exit_intent"}
    review = (sources or {}).get("allocation_review")
    if schema_version >= 5 and review and action != "UNCLEAR":
        selected_kind = ({"BUY": "ADD", "ACCUMULATE": "ADD", "HOLD": "HOLD_EXISTING"}.get(action)
                         or next(kind for kind in kinds if EXIT_INTENTS.get(kind) == intent))
        selected = alternatives[kinds.index(selected_kind)]
        if selected.get("regret_horizon") not in review["value"]["horizons"]:
            return {"valid": False, "reason": "regret_horizon_required", "kind": selected_kind}
        cost = selected.get("opportunity_cost")
        comparison = "ADD" if action == "HOLD" else "HOLD_EXISTING"
        if (not isinstance(cost, dict) or cost.get("versus") != comparison
                or not all(isinstance(cost.get(key), str) and cost[key].strip() for key in ("on_recovery", "on_failure"))
                or cost["on_recovery"].strip() == cost["on_failure"].strip()):
            return {"valid": False, "reason": "opportunity_cost_required", "kind": selected_kind}
        if selected_kind == "LIQUIDITY_EXIT":
            need = sources["account.future_cash_need"]["value"]
            if ("account.future_cash_need" not in (selected.get("constraint_refs") or [])
                    or need.get("status") != "qualified" or not need.get("source_ref")):
                return {"valid": False, "reason": "liquidity_need_source_required", "kind": selected_kind}
            return {"valid": True}
        support = selected["support"]
        support = support if isinstance(support, str) else " ".join(support)
        calculation = sources.get("scenario_math", {}).get("value", {})
        citations = calculation.get("market_citation_validation", {}).get("citations", [])
        if not any(f"[{row['citation_id']}]" in support for row in citations):
            return {"valid": False, "reason": "action_support_citation_required", "kind": selected_kind}
    return {"valid":True}


def apply_review(verdict:dict,review:dict) -> None:
    """Qualification never overwrites the market proposal or source validity."""
    verdict["reasoning_review"]=review
    if review.get('status')=='passed' and review.get('issues'):
        # A reported factual/logic defect cannot qualify merely because the
        # checker assigns its own warning/non-blocking severity.
        review={**review,'review_status_before_qualification':'passed','status':'needs_review',
                'qualification_reason':'reported_factual_or_logic_defect'}
        verdict['reasoning_review']=review
    if review.get("status")=="passed":return
    verdict.setdefault("_original_alloc",verdict.get("alloc_cny"))
    verdict["alloc_cny"]=0
    if verdict.get("decision_status")!="DATA_UNTRUSTED":
        verdict.update(decision_status="REVIEW_REQUIRED",qualification_reason="reasoning_"+review.get("status","unavailable"))


def call_review(request,*,agent_factory,ask,asset):
    from openinvest.utils.llm import committee_role_thinking
    contract=request.get('verifier_contract') or {}
    if contract:
        import hashlib
        from pathlib import Path
        from openinvest.utils.llm import get_llm_config_safe
        _,endpoint,runtime_model,provider=get_llm_config_safe()
        expected={'system_prompt_sha256':hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            'implementation_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'runtime_model':runtime_model,'provider':provider,
            'endpoint_sha256':hashlib.sha256(str(endpoint).encode()).hexdigest()}
        if any(contract.get(key)!=value for key,value in expected.items()):
            return {'status':'unavailable','policy':POLICY,'request_sha256':request['request_sha256'],
                    'reason':'verifier_runtime_contract_changed'}
    agent=agent_factory(SYSTEM_PROMPT,search_enabled=False,temperature=0.0,role="reasoning_verifier",asset=asset,
                        round_label="cio_quality",enable_thinking=contract.get("thinking",committee_role_thinking("reasoning_verifier")),response_format={"type":"json_object"},
                        max_output_tokens=contract.get("max_output_tokens"),reasoning_effort=contract.get("reasoning_effort"))
    if agent is None:
        return {"status":"unavailable","policy":POLICY,"request_sha256":request["request_sha256"],"reason":"verifier_capability_unavailable"}
    raw=ask(agent,json.dumps(request,ensure_ascii=False,sort_keys=True))
    if not raw or raw.startswith("[WORKER_UNAVAILABLE] reason="):
        return {"status":"unavailable","policy":POLICY,"request_sha256":request["request_sha256"],"reason":"verifier_call_unavailable","retryable":False}
    result={**parse_review(raw,request),"raw_response":raw}
    if result.get('status')=='invalid_response':result['retryable']=False
    return result
