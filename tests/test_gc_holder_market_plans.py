"""Reviewed GC=F holder plans retain authority without granting a price-trigger bypass."""
from datetime import timedelta
import json
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from openinvest.core import decision_evidence as evidence
from openinvest.core.committee import debate
from openinvest.core.committee.reasoning_quality import CHECKS
from openinvest.core.holder_direction import current_public_verdict
from openinvest.services import review_plans as plans
from openinvest.services import gold_named_review as named
from openinvest.services.gold_named_review import capture_named_gold_close
from tests.test_committee_contract import _mock_for_symbol_path
from tests.test_gold_proxy_portfolio_summary import SYMBOL, proxy_source
from tests.test_market_reference import NOW
from tests.test_gold_reference_review import reference


UP = "The completed futures reference recovered while range volatility cooled."
DOWN = "The medium-term trend remains below its recent resistance."


@pytest.fixture
def run_direct(monkeypatch, proxy_source):
    from openinvest.core.runner import session
    from openinvest.utils import exchange_fee, llm

    pm, rows, _ = proxy_source
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", pm.store.data_root)
    monkeypatch.setattr(evidence, "utc_now", lambda: NOW)
    monkeypatch.setattr("openinvest.services.review_plans._now", lambda now=None: now or NOW)
    _mock_for_symbol_path(monkeypatch)
    monkeypatch.setattr(session, "run_committee", debate.run_committee)
    monkeypatch.setattr(session, "PortfolioManager", lambda: pm)
    monkeypatch.setattr(session, "get_history_data", lambda *_a, **_kw: rows)
    monkeypatch.setattr(exchange_fee, "get_history_data", lambda *_a, **_kw: rows)
    monkeypatch.setattr(session, "analyze_multi_timeframe", lambda *_a, **_kw: UP + "\n" + DOWN)
    monkeypatch.setattr(session, "record_intervention", lambda *_a, **_kw: None)
    monkeypatch.setattr(llm, "get_llm_config_safe", lambda: ("", "https://fixture.invalid", "synthetic-sol-low", "synthetic"))
    monkeypatch.setattr(llm, "supports_json_output", lambda: True)
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    monkeypatch.setenv("INVEST_EVENT_RAG_ENABLED", "false")

    def run(plan_fields, raw_amount=0, starting_close=None, jd_observation=None):
        nonlocal pm
        if starting_close is not None:
            from openinvest.core.portfolio_manager import PortfolioManager

            _set_contract(pm.store, starting_close["symbol"])
            pm = PortfolioManager(pm.store)
            monkeypatch.setattr(named, "capture_named_gold_close", lambda contract: (
                starting_close if contract == starting_close["symbol"] else None))
        if jd_observation is not None:
            from openinvest.core.portfolio_manager import PortfolioManager
            from openinvest.services import jd_gold_quote

            strategy = pm.store.read("strategy")
            targets = [{**target, "gold_review_product": jd_gold_quote.PRODUCT}
                       for target in strategy.metadata["target_assets"]]
            pm.store.write("strategy", "Synthetic", {**strategy.metadata, "target_assets": targets}, "Synthetic")
            pm = PortfolioManager(pm.store)
            monkeypatch.setattr(jd_gold_quote, "capture_jd_gold_quote", lambda: jd_observation)
        scopes = {"HOLD_EXISTING": None, "ADD": None, "REDUCE_RISK": "risk_reduction",
                  "TACTICAL_REENTRY": "tactical_reentry"}
        direction_basis = {"basis": "market_only_for_holder", "support_citation": "support", "counter_citation": "counter"}
        proposal = {
            "verdict": "TRIM", "confidence": .68, "dominant_view": "quant", "suggested_alloc_cny": raw_amount,
            "exit_intent": "risk_reduction",
            "holder_direction": direction_basis,
            "market_assessment": {"direction": "uncertain", "horizon": "five completed sessions",
                                  "support": "[support]", "counterevidence": "[counter]"},
            "alternatives": [{"kind": kind, "applicability": "applicable", "market_evaluation": "mixed",
                              "exit_intent": intent} for kind, intent in scopes.items()],
            "market_citations": [{"citation_id": ident, "source_id": "market", "source_quote": line}
                                 for ident, line in (("support", DOWN), ("counter", UP))],
            "scenario_analysis": [],
            "memo": "The two market observations are compared over a common horizon.",
        }
        proposal.update(plan_fields)

        verifier_calls = []
        def fake_ask(role, text):
            if role == "cio":
                return json.dumps(proposal, ensure_ascii=False)
            if role == "reasoning_verifier":
                request = json.loads(text)
                verifier_calls.append(request["request_sha256"])
                checks = {name: "passed" for name in CHECKS}
                assert set(checks) == set(request["required_checks"])
                return json.dumps({"request_sha256": request["request_sha256"], "checks": checks, "issues": []})
            if role == "risk":
                return "SIGNAL: ok\nMARKET_RISK: ordinary\nLIQUIDITY: available"
            if role == "quant":
                return "SIGNAL: neutral\nSTRENGTH: 5"
            raise AssertionError(role)

        monkeypatch.setattr(debate, "_create_agent", lambda *_a, **kw: kw["role"])
        monkeypatch.setattr(debate, "_ask", fake_ask)
        monkeypatch.setattr(debate, "_parallel_ask", lambda pairs: [fake_ask(*pair) for pair in pairs])
        direct = session.run_committee_for_symbol(
            SYMBOL, max_debate_rounds=1, shared_macro_view="The macro backdrop is mixed.",
            sentiment_brief="INDEP_DEFENSE_FLAG: off",
        )
        assert "error" not in direct
        v = direct["verdict"]
        saved = json.loads((pm.store.root / ".evidence/decisions" / (v["decision_id"] + ".json")).read_text())["payload"]
        h = saved["input_health"]
        assert h["target_symbol"] == SYMBOL
        assert h["position_facts"]["quantity"]["unit"] == "g" and h["position_facts"]["quantity"]["status"] == "qualified"
        assert h["position_facts"]["quote"]["status"] == "unknown"
        assert h["market_reference"]["currency"] == "USD" and h["market_reference"]["unit"] == "oz"
        assert not h.get("native_bank_quote")
        public = current_public_verdict(pm.store.root, SYMBOL, v)
        assert verifier_calls
        return v, public, pm.store
    return run

def plan(metric="quote_price", level=4010, operator=">="):
    return {"conditions": [{"metric": metric, "op": operator, "unit": "CNY/g" if metric == "futures_fx_cny_per_gram" else "USD/oz",
                            "value": level}],
            "logic": "all", "expires_at": (NOW + timedelta(days=2)).isoformat(),
            "change_reason": "After a comparable market close, reassess the proposed direction under the original horizon."}


def _set_contract(store, contract):
    target = {"symbol": SYMBOL, "display_name": "Synthetic gold holder"}
    if contract is not None:
        target["gold_review_contract"] = contract
    store.write("strategy", "strategy", {"target_assets": [target]}, "Synthetic")


def _named_close(contract, end, price):
    market_date = end.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    rows = pd.DataFrame({"CloseRaw": [price]}, index=pd.DatetimeIndex([market_date], tz="America/New_York"))
    identity = {"symbol": contract, "currency": "USD", "instrumentType": "FUTURE",
                "exchangeTimezoneName": "America/New_York"}
    schedule = {**identity, "tradingPeriods": [[{"start": (end - timedelta(hours=8)).timestamp(),
                                                "end": end.timestamp()}]]}
    requested, received, schedule_received = [end + timedelta(seconds=delay) for delay in (1, 2, 3)]
    return capture_named_gold_close(
        contract, fetch=lambda _: (rows, identity, requested, received, schedule, schedule_received),
        now=schedule_received,
    )


def test_confirmed_holder_public_plans_are_saved_and_wait_for_comparable_quotes(run_direct):
    v, public, store = run_direct({"review_plan": plan(), "risk_review_plan": plan(level=3930, operator="<")})
    assert public["verdict"] == "TRIM" and v["reasoning_review"]["status"] == "passed"
    assert not evidence.review_plan_parent_qualified(v,"review")
    saved, risk = [store.state_get(plans._key(SYMBOL, purpose)) for purpose in ("review", "risk")]
    assert saved is not None and risk is not None, v.get("review_plan_state")
    assert all(r.get("state") == "active" and r["execution_authorized"] is False for r in (saved,risk)), (saved, risk)
    assert all(plans.plan_qualification(store,SYMBOL,record,purpose=record["purpose"])["allowed"] for record in (saved,risk))
    assert "等待可核对的同口径期货证据" in plans.plan_brief(store,SYMBOL,purpose="review")
    at=NOW+timedelta(hours=1)
    assert plans.observe_quote(store,SYMBOL,4060,now=at,queue=False)["state"] == "active"
    assert plans.observe_quote(store,SYMBOL,3900,now=at,queue=False,purpose="risk")["state"] == "active"
    assert not plans.plan_qualification(store,SYMBOL,{**saved,"state":"triggered"})["allowed"]
    replacement={**plan(level=3900), "replaces_plan_id":saved["plan_id"]}
    plans.update_plan(store,SYMBOL,replacement,evidence_id="unissued",now=at)
    assert store.state_get(plans._key(SYMBOL,"review"))["plan_id"] == saved["plan_id"]
    plans.persist_decision_plans(store, "OTHER", dict(v), v["decision_id"])
    assert not store.state_get(plans._key("OTHER", "review"))
    ref=v["reasoning_review"]["request_sha256"]
    (store.root/".evidence/reasoning/receipts"/(ref+".json")).unlink()
    assert not plans.plan_qualification(store,SYMBOL,saved)["allowed"]


def test_fx_pair_without_roll_identity_cannot_trigger_a_holder_plan(run_direct):
    _, public, store = run_direct({"review_plan":plan("futures_fx_cny_per_gram",719)})
    assert public["verdict"] == "TRIM"
    record=store.state_get(plans._key(SYMBOL,"review"))
    assert record.get("state")=="active" and plans.plan_qualification(store,SYMBOL,record)["allowed"], record
    at=NOW+timedelta(hours=1)
    updated=plans.update_plan(store,SYMBOL,now=at,_gold_reference=reference(at))
    assert updated["state"]=="active" and "trigger_observation" not in updated


def test_raw_nonzero_amount_cannot_create_market_only_plan(run_direct):
    v, public, store = run_direct({"review_plan":plan()},raw_amount=-500)
    assert v["reasoning_review"]["status"]=="passed" and public["verdict"]=="TRIM"
    state=store.state_get(plans._key(SYMBOL,"review"))
    assert not (state or {}).get("plan_id")
    assert not list((store.root/".evidence/review_plans").glob("*.json"))


def test_exact_named_contract_can_trigger_only_internal_review(run_direct, monkeypatch):
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.services.notification_outbox import NotificationOutbox

    contract, different = "GCZ26.CMX", "GCG27.CMX"
    start = _named_close(contract, NOW - timedelta(hours=1), 4000.0)
    assert start
    _, public, store = run_direct({"review_plan": plan("named_gold_close_usd_per_oz")}, starting_close=start)
    assert public["verdict"] == "TRIM"
    saved = store.state_get(plans._key(SYMBOL, "review"))
    assert saved.get("state") == "active" and saved.get("named_gold_contract") == contract, saved
    assert plans.plan_qualification(store, SYMBOL, saved)["allowed"]
    end = NOW + timedelta(days=1)
    now = end + timedelta(seconds=4)
    right = _named_close(contract, end, 4010.0)
    wrong = _named_close(different, end, 4100.0)
    assert right and wrong
    calls = []

    def capture(selected):
        calls.append(selected)
        return right

    monkeypatch.setattr(named, "capture_named_gold_close", capture)
    assert plans.observe_quote(store, SYMBOL, 4100, now=now, queue=False)["state"] == "active"
    assert not calls  # A fixed historical cutoff never starts a new lookup.
    assert plans.observe_quote(store, SYMBOL, 4100, now=now, queue=False, _named_gold_close=wrong)["state"] == "active"
    assert plans.observe_quote(store, SYMBOL, 4100, now=now, queue=False, _named_gold_close=start)["state"] == "active"
    unreceived_at = end + timedelta(seconds=1)
    assert plans.observe_quote(store, SYMBOL, 4100, now=unreceived_at, queue=False,
                               _named_gold_close=right)["state"] == "active"

    _set_contract(store, different)
    monkeypatch.setattr(plans, "_now", lambda explicit=None: explicit or now)
    assert plans.observe_quote(store, SYMBOL, 4100, queue=False)["state"] == "active"
    assert not calls
    _set_contract(store, contract)
    triggered = plans.observe_quote(store, SYMBOL, 0)
    assert triggered["state"] == "triggered" and triggered["execution_authorized"] is False
    assert calls == [contract] and triggered["trigger_observation"]["named_close"] == right
    with NotificationOutbox(store).connection() as db:
        (policy, payload), = db.execute("SELECT policy,payload FROM notifications WHERE category='plan_review'").fetchall()
    assert policy == "internal" and plans.plan_notice_current(store, json.loads(payload), now=now)
    _set_contract(store, None)
    assert not plans.plan_notice_current(store, json.loads(payload), now=now)
    _set_contract(store, contract)
    assert plans.plan_notice_current(store, json.loads(payload), now=now)
    receipt, = (store.root / ".evidence/gold_reference_triggers").glob("*.json")
    Eligibility(store.data_root).revoke("gold_reference_trigger:" + receipt.stem, "synthetic withdrawal")
    assert not plans.plan_qualification(store, SYMBOL, triggered)["allowed"]


def test_later_named_capture_rebases_only_the_live_observation_clock(run_direct, monkeypatch):
    from tests.test_review_plans_quality import _bound_family_plan

    contract = "GCZ26.CMX"
    anchor = _named_close(contract, NOW - timedelta(hours=1), 4000.0)
    _, _, store = run_direct({"review_plan": plan("named_gold_close_usd_per_oz")}, starting_close=anchor)
    _bound_family_plan(store, plan("futures_fx_cny_per_gram", 719), {}, symbol=SYMBOL, now=NOW, purpose="risk")
    end = NOW + timedelta(days=1)
    fresh = _named_close(contract, end, 4020.0)
    after_fx, after_named = end + timedelta(seconds=1), end + timedelta(seconds=4)
    tick = [end]

    def fx_capture(_):
        tick[0] = after_fx
        return reference(after_fx), after_fx

    def named_capture(_):
        tick[0] = after_named
        return fresh

    monkeypatch.setattr(plans, "_now", lambda explicit=None: explicit or tick[0])
    monkeypatch.setattr(plans, "_capture_gold_reference", fx_capture)
    monkeypatch.setattr(named, "capture_named_gold_close", named_capture)
    plan1 = plans.observe_quote(store, SYMBOL, 4050, queue=False)
    plan2 = store.state_get(plans._key(SYMBOL, "risk"))
    assert plan1["state"] == plan2["state"] == "triggered"
    assert plan1["changed_at"] == after_named.isoformat()
    assert plan2["trigger_observation"]["evidence_mode"] == "futures_fx_reference"
