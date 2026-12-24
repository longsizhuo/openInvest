from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core.memory_store import MemoryStore
from openinvest.services.review_plans import update_plan, check_conditions, plan_brief
from openinvest.services.decision_quality import findings
from tests.integrity_helpers import reviewed_event_storage


NOW = datetime(2026,11,6,9,tzinfo=timezone.utc)
BANK_GOLD = "BOT-CNY-GOLD"


def plan(price=105):
    return {"conditions":[{"metric":"quote_price","op":">=","value":price,"unit":"USD/unit"}],
            "logic":"all","expires_at":(NOW+timedelta(days=7)).isoformat()}


@pytest.mark.parametrize("logic,rows,operator,value,implied,explicit_bid", [
    ("all", [("bank_bid", ">=", 722.50), ("bank_ask", ">", 719.55)], ">=", "722.5", [1], True),
    ("all", [("bank_bid", ">=", 722.5), ("bank_ask", ">", 722.5)], ">", "722.5", [], True),
    ("all", [("price_cny_per_gram", ">", 572.925)], ">", "572.925", [], False),
    ("any", [("bank_bid", ">", 722.5), ("bank_ask", ">=", 722.5)], ">=", "722.5", [], False),
    ("any", [("bank_bid", ">=", 722.5), ("bank_ask", "<=", 719.55)], None, None, [], False),
])
def test_native_opportunity_conditions_imply_only_bound_ask_cost(logic, rows, operator, value, implied, explicit_bid):
    from openinvest.services.review_plans import bank_opportunity_price_constraints

    conditions = [{"metric": name, "op": op, "value": price, "unit": "CNY/g"} for name, op, price in rows]
    result = bank_opportunity_price_constraints({"logic": logic, "conditions": conditions})
    assert result == {
        "ask_lower_bound_before_fees": {"operator": operator, "value": value, "unit": "CNY/g"} if operator else None,
        "ask_lower_conditions_implied_by_bid_or_midpoint": implied,
        "explicit_bid_lower_bound_required": explicit_bid,
    }


def test_invalid_staged_opportunity_produces_no_price_implications():
    from openinvest.services.review_plans import bank_opportunity_price_constraints

    invalid = {"conditions": [{"metric": [], "op": ">", "unit": "CNY/g", "value": 720.0}]}
    assert bank_opportunity_price_constraints(invalid) is None


def test_reached_condition_survives_replacement_and_never_authorizes_execution(tmp_path):
    store=MemoryStore(tmp_path/"memory")
    first=update_plan(store,"SYNTHETIC",plan(),evidence_id="first",now=NOW)
    replacement={**plan(110),"replaces_plan_id":first["plan_id"],"change_reason":"new evidence requires review"}
    second=update_plan(store,"SYNTHETIC",replacement,
                       observations={"quote_price":{"value":106,"unit":"USD/unit"}},evidence_id="second",now=NOW+timedelta(hours=1))
    assert second["state"] == "active" and not second["execution_authorized"]
    assert second["alerts"][0]["plan_id"] == first["plan_id"]
    assert second["alerts"][0]["spec"]["conditions"][0]["value"] == 105
    rows=findings(store.root)
    assert any(r.get("one_shot") and "conditions_met" in r["text"] for r in rows)
    assert '"alerts"' not in plan_brief(store,"SYNTHETIC")  # no accumulating old prompt context


def test_silent_moving_target_rejected_and_wrong_unit_does_not_trigger(tmp_path):
    store=MemoryStore(tmp_path/"memory")
    first=update_plan(store,"SYNTHETIC",plan(),now=NOW)
    rejected=update_plan(store,"SYNTHETIC",plan(120),now=NOW)
    assert rejected["plan_id"] == first["plan_id"]
    assert rejected["spec"]["conditions"][0]["value"] == 105
    assert rejected["last_error"] == "replacement_requires_old_plan_id_and_reason"
    assert not check_conditions(first["spec"],{"quote_price":{"value":106,"unit":"CNY/g"}})
    assert not check_conditions(first["spec"],{"quote_price":{"value":106,"unit":"USD/unit","stale":True}})


def test_verified_hold_cannot_install_a_review_using_the_reassessment_predecessor(tmp_path, monkeypatch):
    from openinvest.core import decision_evidence
    from openinvest.services import review_plans

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: NOW)
    monkeypatch.setattr(review_plans, "_now", lambda value=None: value or NOW)
    spec = _next_posting_spec(NOW + timedelta(minutes=15))
    conditional = {"verdict": "ACCUMULATE", "alloc_cny": 100, "reasoning_review": {"status": "passed"},
                   "reassessment_plan": spec, "_raw_proposal": {"verdict": "ACCUMULATE", "reassessment_plan": spec}}
    health = {"target_symbol": BANK_GOLD}
    decision_evidence.enforce_input_health(conditional, health)
    context = decision_evidence.prepare_context(store.root, BANK_GOLD, {}, model="synthetic")
    ancestor = decision_evidence.record_decision(store.root, BANK_GOLD, {}, conditional, health,
                                                context_id=context["context_id"])
    review_plans.persist_decision_plans(store, BANK_GOLD, conditional, ancestor["decision_id"])
    prior = conditional["reassessment_plan_state"]
    assert prior["state"] == "active"
    wrong = {**spec, "replaces_plan_id": prior["plan_id"]}
    hold = {"verdict": "HOLD", "decision_status": "READY", "reasoning_review": {"status": "passed"},
            "review_plan": wrong, "_raw_proposal": {"verdict": "HOLD", "review_plan": wrong}}
    context = decision_evidence.prepare_context(store.root, BANK_GOLD, {}, model="synthetic")
    answer = decision_evidence.record_decision(store.root, BANK_GOLD, {}, hold, {}, context_id=context["context_id"])
    review_plans.persist_decision_plans(store, BANK_GOLD, hold, answer["decision_id"])

    assert hold["review_plan_state"]["last_error"] == "replacement_requires_old_plan_id_and_reason"
    assert not (store.root / ".state" / f'{review_plans._key(BANK_GOLD, "review")}.json').exists()
    assert store.state_get(review_plans._key(BANK_GOLD, "reassessment")) == prior
    assert decision_evidence.advice_qualified(hold)
    assert list((store.root / ".evidence/review_plans").glob("*.json")) == [
        store.root / ".evidence/review_plans" / f'{prior["plan_id"]}.json'
    ]


def test_only_the_exact_installed_replacement_can_retry_an_old_predecessor(tmp_path):
    from openinvest.services.review_plans import _key

    store = MemoryStore(tmp_path / "memory")
    symbol = "SYNTHETIC"
    old = update_plan(store, symbol, plan(), evidence_id="old-draft", now=NOW)
    draft = {**plan(110), "replaces_plan_id": old["plan_id"], "change_reason": "The market premise changed."}
    current = update_plan(store, symbol, draft, evidence_id="new-draft", now=NOW)
    assert current["plan_id"] != old["plan_id"]
    state = store.root / ".state" / f'{_key(symbol, "review")}.json'
    original = state.read_bytes()
    now = NOW + timedelta(hours=1)
    observations = {"quote_price": {"value": 111, "unit": "USD/unit"}}
    assert update_plan(store, symbol, draft, evidence_id="new-draft", now=now, observations=observations) == current
    assert update_plan(store, symbol, draft, evidence_id="new-draft", now=NOW + timedelta(days=8)) == current
    for bad, evidence_id in (
        ({**draft, "replaces_plan_id": "a" * 32}, "new-draft"),
        ({**draft, "change_reason": "Different basis."}, "new-draft"),
        ({**draft, "conditions": plan(115)["conditions"]}, "new-draft"),
        (draft, "unrelated-draft"),
    ):
        result = update_plan(store, symbol, bad, evidence_id=evidence_id, now=now, observations=observations)
        assert result["last_error"] == "replacement_requires_old_plan_id_and_reason"
        assert state.read_bytes() == original


def test_sealed_plan_requires_the_same_predecessor_as_its_parent_draft(tmp_path):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import plan_qualification

    store = MemoryStore(tmp_path / "memory")
    symbol = "SYNTHETIC"
    original = _bound_family_plan(store, plan(), {"event_brief": ""})
    assert plan_qualification(store, symbol, original)["allowed"]
    # Old writers could seal a new plan with no predecessor even though the
    # independently reviewed parent supplied one that belonged to another slot.
    path = store.root / ".evidence/decisions" / f'{original["evidence_id"]}.json'
    envelope = json.loads(path.read_bytes())
    envelope["payload"]["validated_proposal"]["review_plan"]["replaces_plan_id"] = "f" * 32
    envelope["sha256"] = digest(envelope["payload"])
    path.write_text(json.dumps(envelope), encoding="utf-8")
    denied = plan_qualification(store, symbol, original)
    assert not denied["allowed"] and denied["detail"] == "plan_replacement_differs_from_parent_proposal"


def test_missing_observation_and_expiry_are_not_a_buy_signal(tmp_path):
    store=MemoryStore(tmp_path/"memory")
    p=plan();p["conditions"].append({"metric":"vix","op":"<","value":18,"unit":"points"})
    first=update_plan(store,"SYNTHETIC",p,now=NOW)
    unchanged=update_plan(store,"SYNTHETIC",observations={"quote_price":{"value":106,"unit":"USD/unit"}},now=NOW)
    assert unchanged["state"] == "active"
    expired=update_plan(store,"SYNTHETIC",now=NOW+timedelta(days=8))
    assert expired["state"] == "expired" and not expired["execution_authorized"]


def test_constant_hold_has_independent_quality_alert(tmp_path):
    store=MemoryStore(tmp_path/"memory")
    count=0;day=NOW
    while count<20:
        if day.weekday()<5:
            p=store.root/".committee"/day.date().isoformat()/"SYNTHETIC.md"
            p.parent.mkdir(parents=True)
            p.write_text(f"# Committee: Synthetic\n**Date**: {day.date()}\n**Symbol**: SYNTHETIC\n**Verdict**: HOLD (confidence 0.7)\n")
            count+=1
        day-=timedelta(days=1)
    rows=findings(store.root)
    assert len(rows)==1 and "[QUALITY_ALERT]" in rows[0]["text"]
    assert "20" in rows[0]["text"] and "不是交易指令" in rows[0]["text"]


@pytest.mark.parametrize("symbol,currency", [("1024.HK","HKD"),("NDQ.AX","AUD")])
def test_legacy_bare_currency_plan_triggers_without_moving_target(tmp_path,symbol,currency):
    store=MemoryStore(tmp_path/"memory")
    old={"symbol":symbol,"plan_id":"original-plan","state":"active","created_at":NOW.isoformat(),"changed_at":NOW.isoformat(),
         "spec":{**plan(),"intent":"review_only"},"execution_authorized":False}
    old['spec']['conditions'][0]['unit']=currency
    store.state_set('review_plan_'+symbol.replace('.','_'),old)
    reached=update_plan(store,symbol,observations={'quote_price':{'value':106,'unit':currency+'/unit'}},now=NOW)
    assert reached['state']=='triggered' and reached['plan_id']=='original-plan'
    assert reached['spec']==old['spec'] and reached['spec']['conditions'][0]['value']==105


@pytest.mark.parametrize("symbol,unit", [("GC=F","USD"),("1024.HK","USD/unit"),("NDQ.AX","CNY/g")])
def test_invalid_plan_unit_is_an_immediate_quality_alert(tmp_path,symbol,unit):
    store=MemoryStore(tmp_path/"memory");spec=plan();spec['conditions'][0]['unit']=unit
    result=update_plan(store,symbol,spec,now=NOW)
    assert 'unit/asset mismatch' in result['last_error']
    assert any('QUALITY_ALERT' in row['text'] for row in findings(store.root))


def test_equivalent_unit_resubmission_keeps_identity_and_clears_resolved_error(tmp_path):
    store=MemoryStore(tmp_path/"memory");spec=plan();spec['conditions'][0]['unit']='AUD'
    original=update_plan(store,'NDQ.AX',spec,now=NOW)
    assert original['spec']['conditions'][0]['unit']=='AUD/unit'
    update_plan(store,'NDQ.AX',{**spec,'expires_at':'bad'},now=NOW)
    fixed=update_plan(store,'NDQ.AX',spec,now=NOW)
    assert fixed['plan_id']==original['plan_id'] and 'last_error' not in fixed



def test_uncertain_native_scale_is_not_equated_to_a_currency(tmp_path):
    from openinvest.services.review_plans import observe_quote
    store=MemoryStore(tmp_path/"memory");old=plan(price=30);old['conditions'][0]['unit']='GBP'
    original={"symbol":"SHEL.L","plan_id":"original-pence-unknown","state":"active","created_at":NOW.isoformat(),
              "changed_at":NOW.isoformat(),"spec":{**old,"intent":"review_only"},"execution_authorized":False}
    store.state_set('review_plan_SHEL_L',original)
    result=observe_quote(store,'SHEL.L',3000,now=NOW)
    assert result['state']=='active' and result['spec']==original['spec']
    assert 'native_quote_unit_unverified' in result['last_error']
    repeated=observe_quote(store,'SHEL.L',3001,now=NOW+timedelta(minutes=5))
    assert repeated['alerts']==result['alerts'] and len(repeated['alerts'])==1
    assert repeated['spec']==original['spec']
    expired=observe_quote(store,'SHEL.L',3001,now=NOW+timedelta(days=8))
    assert expired['state']=='expired' and len(expired['alerts'])==2
    assert not check_conditions(old,{'quote_price':{'value':3000,'unit':'GBP/unit'}})
    assert any('native_quote_unit_unverified' in row['text'] for row in findings(store.root))


def test_plan_id_cannot_be_transplanted_between_review_and_risk_purposes(tmp_path):
    store=MemoryStore(tmp_path/'memory')
    ordinary=update_plan(store,'SYNTHETIC',plan(),evidence_id='synthetic-original',now=NOW)
    attempted=update_plan(store,'SYNTHETIC',{**plan(),'plan_id':ordinary['plan_id']},purpose='risk',now=NOW)
    assert 'plan_id' not in attempted and attempted['last_error']=='plan_id_not_owned_by_symbol_and_purpose'
    assert store.state_get('review_plan_SYNTHETIC')['plan_id']==ordinary['plan_id']
    same=update_plan(store,'SYNTHETIC',{**plan(),'plan_id':ordinary['plan_id']},now=NOW)
    assert same['plan_id']==ordinary['plan_id']


def test_unknown_parent_target_never_reenters_model_account_context(tmp_path):
    store=MemoryStore(tmp_path/'memory')
    old=update_plan(store,'SYNTHETIC',plan(price=876.54321),evidence_id='nonexistent-parent',now=NOW)
    brief=plan_brief(store,'SYNTHETIC')
    assert '[QUALITY_ALERT]' in brief and '876.54321' not in brief
    assert old['plan_id'] in brief and store.state_get('review_plan_SYNTHETIC')['spec']==old['spec']
    assert any('父决策' in row['text'] for row in findings(store.root))


def test_same_conditions_can_be_explicitly_rejustified_without_moving_target(tmp_path):
    store=MemoryStore(tmp_path/'memory')
    old=update_plan(store,'SYNTHETIC',plan(),evidence_id='old-parent',now=NOW)
    duplicate=update_plan(store,'SYNTHETIC',plan(),evidence_id='another-parent',now=NOW)
    assert duplicate['plan_id']==old['plan_id'] and duplicate['evidence_id']=='old-parent'
    new=update_plan(store,'SYNTHETIC',{**plan(),'replaces_plan_id':old['plan_id'],'change_reason':'Independent current inputs support the same condition'},
                    evidence_id='new-parent',now=NOW)
    assert new['plan_id']!=old['plan_id'] and new['spec']==old['spec'] and new['evidence_id']=='new-parent'


def test_independent_quality_monitor_reads_current_parent_not_cached_qualification(tmp_path):
    store=MemoryStore(tmp_path/'memory')
    saved=update_plan(store,'SYNTHETIC',plan(),evidence_id='unknown-parent',now=NOW)
    saved['qualification']={'allowed':True}
    store.state_set('review_plan_SYNTHETIC',saved)
    assert any('父决策' in row['text'] for row in findings(store.root))


def test_sealed_plan_parent_matches_purpose_spec_and_revocation_but_outlives_advice_cache(tmp_path,monkeypatch):
    from openinvest.core import decision_evidence as evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import plan_qualification
    store=MemoryStore(tmp_path/'memory');monkeypatch.setattr(evidence,'code_version',lambda:'synthetic-version')
    context_id='a'*32;decision_id='b'*32
    spec=plan()
    parent={'symbol':'SYNTHETIC','decision_id':decision_id,'origin':'prospective','code_version':'synthetic-version','context_id':context_id,
            'validated_proposal':{'verdict':'HOLD','decision_status':'READY','reasoning_review':{'status':'passed'},'review_plan':spec}}
    context={'symbol':'SYNTHETIC','context_id':context_id,'prepared_at':(NOW-timedelta(days=2)).isoformat(),'source_event_versions':{},
             'source_plan_lineage_captured':True,
             'source_event_lineage_captured':True,'inputs':{'event_brief':'','prior_insights':''}}
    def seal(kind,ident,payload):
        p=store.root/'.evidence'/kind/(ident+'.json');p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(json.dumps({'payload':payload,'sha256':digest(payload)}))
    seal('decisions',decision_id,parent);seal('contexts',context_id,context)
    saved=update_plan(store,'SYNTHETIC',spec,evidence_id=decision_id,now=NOW)
    assert plan_qualification(store,'SYNTHETIC',saved)['allowed']
    assert not plan_qualification(store,'SYNTHETIC',saved,purpose='risk')['allowed']
    tampered=json.loads(json.dumps(saved));tampered['spec']['conditions'][0]['value']=999
    assert not plan_qualification(store,'SYNTHETIC',tampered)['allowed']
    bad={**parent,'validated_proposal':{**parent['validated_proposal'],'reasoning_review':{'status':'failed'}}}
    seal('decisions',decision_id,bad)
    assert not plan_qualification(store,'SYNTHETIC',saved)['allowed']
    seal('decisions',decision_id,parent)
    folder=store.data_root/'integrity';folder.mkdir()
    (folder/'eligibility.json').write_text(json.dumps({'schema': 1, 'artifacts': {}}))
    (folder/'exclusions.jsonl').write_text(json.dumps({'artifact_id':'decision:'+decision_id})+'\n')
    assert not plan_qualification(store,'SYNTHETIC',saved)['allowed']


def _bound_family_plan(store,spec,inputs,*,purpose='review',symbol='SYNTHETIC',now=NOW):
    from openinvest.core.decision_evidence import prepare_context,record_decision
    ctx=prepare_context(store.root,symbol,inputs,model='synthetic')
    field='risk_review_plan' if purpose=='risk' else 'review_plan'
    verdict={'verdict':'HOLD','decision_status':'READY','reasoning_review':{'status':'passed'},field:spec}
    if spec.get('next_bank_posting') is True:
        verdict['_raw_proposal'] = {'verdict': 'HOLD', field: spec}
    parent=record_decision(store.root,symbol,{},verdict,{},context_id=ctx['context_id'])
    return update_plan(store,symbol,spec,evidence_id=parent['decision_id'],now=now,purpose=purpose)


def _bank_quote(at, *, origin="archival"):
    return {
        "source_id": "bank_of_taiwan_gold_passbook_after_hours", "symbol": BANK_GOLD,
        "currency": "CNY", "unit": "g", "bid": 364.95, "ask": 370.35,
        "observed_at": at.isoformat(), "received_at": at.isoformat(),
        "snapshot_sha256": "0" * 64, "origin": origin,
    }


def _next_posting_spec(expiry):
    return {"next_bank_posting": True, "conditions": [], "logic": "all", "expires_at": expiry.isoformat(),
            "change_reason": "Reassess the position against the first fresh two-sided bank quote."}


def test_first_posting_plan_requires_a_window_before_expiry(tmp_path, monkeypatch):
    from openinvest.core import decision_evidence
    from openinvest.services.native_bank_calendar import next_scheduled_bank_posting

    store = MemoryStore(tmp_path / "memory")
    prepared = datetime.fromisoformat("2024-04-04T08:05:00+08:00")
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: prepared)
    next_window = next_scheduled_bank_posting(prepared)
    assert next_window.opens_at.isoformat() == "2024-04-08T16:00:00+08:00"
    assert next_window.closes_at.isoformat() == "2024-04-08T20:00:00+08:00"

    for expiry in (prepared + timedelta(days=1), next_window.opens_at):
        spec = _next_posting_spec(expiry)
        result = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD, now=prepared)
        assert "plan_id" not in result
        assert result["last_error"] == "next_bank_posting_expires_before_scheduled_window"
    spec = _next_posting_spec(next_window.closes_at)
    installed = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD, now=prepared)
    assert installed["state"] == "active" and installed["spec"]["expires_at"] == spec["expires_at"]


def test_untriggered_bank_review_expiry_has_one_quality_notice_and_keeps_original_deadline(tmp_path):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    expiry = datetime(2025, 2, 13, 9, 5, tzinfo=timezone.utc)
    spec = _next_posting_spec(expiry)
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD, now=expiry - timedelta(hours=1))
    key = f"quality:next_bank_posting_expiry:{saved['plan_id']}"

    def notices():
        return [row for row in findings(store.root) if saved["plan_id"] in row["key"] or saved["plan_id"] in row["text"]]

    entry, = notices()
    assert entry["key"] == key and entry["since"] == expiry and entry["one_shot"] is True
    assert entry["resolution_state"] == "expired_without_recorded_posting_review"
    assert "未记录用于该复核的核准双边挂牌" in entry["text"]
    assert "停市" not in entry["text"]

    later = expiry + timedelta(days=1)
    quote = _bank_quote(later, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    expired = observe_native_bank_quote(store, BANK_GOLD, quote, now=later)
    assert expired["state"] == "expired" and expired["spec"]["expires_at"] == expiry.isoformat()
    assert "notification_id" not in expired and "trigger_observation" not in expired
    assert notices() == [entry]

    (store.root / ".state/job_watchdog_alerts.json").write_text(json.dumps([key + "#once"]))
    assert not notices()


@pytest.mark.parametrize("mode", ["sequential", "joint", "late_queue"])
def test_ordinary_bank_plan_causes_keep_their_first_outbox_claim(tmp_path, mode):
    from concurrent.futures import ThreadPoolExecutor

    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    expiry = (NOW + timedelta(hours=1)).isoformat()
    common = {"logic": "all", "expires_at": expiry}
    review = _bound_family_plan(store, {**common, "conditions": [
        {"metric": "bank_bid", "op": ">=", "value": 364.5, "unit": "CNY/g"},
    ]}, {}, symbol=BANK_GOLD)
    risk = _bound_family_plan(store, {**common, "conditions": [
        {"metric": "bank_bid", "op": "<", "value": 365 if mode == "joint" else 364, "unit": "CNY/g"},
    ]}, {}, symbol=BANK_GOLD, purpose="risk")
    first_at = NOW + timedelta(minutes=1)
    first = _bank_quote(first_at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(first), first)
    initial = observe_native_bank_quote(store, BANK_GOLD, first, now=first_at, queue=mode != "late_queue")
    first_id = initial.get("notification_id")
    original_receipt = NotificationOutbox(store).receipt(first_id) if first_id else None
    second_at = first_at + timedelta(minutes=1)
    second = {**_bank_quote(second_at, origin="live"), "bid": 363.95}
    approve(store.data_root, "native_bank_quote:" + digest(second), second)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: observe_native_bank_quote(store, BANK_GOLD, second, now=second_at), range(2)))
    outbox = NotificationOutbox(store)
    with outbox.connection() as db:
        notices = {row["id"]: json.loads(row["payload"])["plan_causes"]
                   for row in db.execute("SELECT id,payload FROM notifications WHERE category='plan_review'")}
    review_cause, risk_cause = ([record["plan_id"], "triggered"] for record in (review, risk))
    if mode == "joint":
        assert notices == {first_id: sorted((review_cause, risk_cause))}
    elif mode == "sequential":
        assert notices[first_id] == [review_cause]
        assert [causes for ident, causes in notices.items() if ident != first_id] == [[risk_cause]]
    else:
        assert first_id is None
        assert sorted(notices.values()) == sorted(([review_cause], [risk_cause]))
    if first_id:
        assert outbox.receipt(first_id) == original_receipt


@pytest.mark.parametrize("delivery", ["suppressed", "unknown", "accepted"])
def test_only_definitively_unsent_replaced_joint_plan_releases_other_cause(tmp_path, delivery):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote, plan_notice_current
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    common = {"logic": "all", "expires_at": (NOW + timedelta(hours=1)).isoformat()}
    review = _bound_family_plan(store, {**common, "conditions": [
        {"metric": "bank_bid", "op": ">=", "value": 364.5, "unit": "CNY/g"},
    ]}, {}, symbol=BANK_GOLD)
    risk = _bound_family_plan(store, {**common, "conditions": [
        {"metric": "bank_bid", "op": "<", "value": 365, "unit": "CNY/g"},
    ]}, {}, symbol=BANK_GOLD, purpose="risk")
    first_at = NOW + timedelta(minutes=1)
    first = _bank_quote(first_at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(first), first)
    first_id = observe_native_bank_quote(store, BANK_GOLD, first, now=first_at)["notification_id"]
    outbox = NotificationOutbox(store)
    second_at = first_at + timedelta(minutes=1)
    replacement = _bound_family_plan(store, {**common, "conditions": [
        {"metric": "bank_bid", "op": ">=", "value": 400, "unit": "CNY/g"},
    ], "replaces_plan_id": review["plan_id"], "change_reason": "Use a newly reviewed condition."},
        {}, symbol=BANK_GOLD, now=second_at)
    assert replacement["replaces_plan_id"] == review["plan_id"]
    with outbox.connection() as db:
        prior = json.loads(db.execute("SELECT payload FROM notifications WHERE id=?", (first_id,)).fetchone()[0])
        assert not plan_notice_current(store, prior, now=second_at)
        db.execute("UPDATE followups SET status='revoked' WHERE notification_id=?", (first_id,))
        error = "plan_no_longer_current" if delivery == "suppressed" else None
        db.execute("UPDATE deliveries SET status=?, attempts=1, last_error=? WHERE notification_id=?",
                   (delivery, error, first_id))
    receipt = outbox.receipt(first_id)
    new_id = observe_native_bank_quote(store, BANK_GOLD, first, now=second_at)["notification_id"]
    with outbox.connection() as db:
        notices = {row["id"]: json.loads(row["payload"])
                   for row in db.execute("SELECT id,payload FROM notifications WHERE category='plan_review'")}
    if delivery == "suppressed":
        assert set(notices) == {first_id, new_id} and first_id != new_id
        assert notices[new_id]["plan_causes"] == [[risk["plan_id"], "triggered"]]
        assert plan_notice_current(store, notices[new_id], now=second_at)
        assert observe_native_bank_quote(store, BANK_GOLD, first, now=second_at)["notification_id"] == new_id
    else:
        assert list(notices) == [first_id] and first_id == new_id
    assert notices[first_id] == prior and outbox.receipt(first_id) == receipt


def test_next_bank_posting_requires_an_explicit_reviewed_hold(tmp_path):
    from openinvest.core.decision_evidence import prepare_context, record_decision
    from openinvest.services.review_plans import validate_plan

    store = MemoryStore(tmp_path / "memory")
    spec = _next_posting_spec(NOW + timedelta(days=1))
    for malformed, symbol, purpose in (
        (spec, "GC=F", "review"), (spec, BANK_GOLD, "risk"),
        ({**spec, "next_bank_posting": 1}, BANK_GOLD, "review"),
        ({**spec, "conditions": plan()["conditions"]}, BANK_GOLD, "review"),
        ({**spec, "logic": "any"}, BANK_GOLD, "review"),
    ):
        with pytest.raises(ValueError, match="invalid_next_bank_posting_plan"):
            validate_plan(malformed, NOW, symbol, purpose=purpose)
    assert not check_conditions(spec, {"bank_ask": {"value": 700, "unit": "CNY/g"}})

    context = prepare_context(store.root, BANK_GOLD, {"event_brief": ""}, model="synthetic")
    for raw, review in (("ACCUMULATE", "passed"), ("HOLD", "needs_review")):
        final = {"verdict": "HOLD", "decision_status": "READY", "reasoning_review": {"status": review},
                 "review_plan": spec, "_raw_proposal": {"verdict": raw, "review_plan": spec}}
        decision = record_decision(store.root, BANK_GOLD, {}, final, {}, context_id=context["context_id"])
        denied = update_plan(store, BANK_GOLD, spec, evidence_id=decision["decision_id"], now=NOW)
        assert "plan_id" not in denied and denied["last_error"] == "next_bank_posting_parent_unqualified"

    hold = {"verdict": "HOLD", "decision_status": "READY", "reasoning_review": {"status": "passed"},
            "review_plan": spec, "_raw_proposal": {"verdict": "HOLD", "review_plan": spec}}
    superseded = record_decision(store.root, BANK_GOLD, {}, hold, {}, context_id=context["context_id"])
    newer = prepare_context(store.root, BANK_GOLD, {"event_brief": "New current evidence"}, model="synthetic")
    record_decision(store.root, BANK_GOLD, {}, {**hold, "review_plan": None}, {}, context_id=newer["context_id"])
    denied = update_plan(store, BANK_GOLD, spec, evidence_id=superseded["decision_id"], now=NOW)
    assert "plan_id" not in denied and not list((store.root / ".evidence/review_plans").glob("*.json"))


@pytest.mark.parametrize("change", ["same_active", "different_expiry", "after_live_trigger"])
def test_next_bank_posting_keeps_one_active_plan_and_the_new_memo(tmp_path, monkeypatch, change):
    from openinvest.core import decision_evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services import review_plans
    from tests.integrity_helpers import approve

    clock = [NOW]
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: clock[0])
    monkeypatch.setattr(review_plans, "_now", lambda value=None: value or clock[0])
    store = MemoryStore(tmp_path / "memory")
    expiry = NOW + timedelta(minutes=15)
    spec = _next_posting_spec(expiry)
    original = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD, now=clock[0])
    clock[0] += timedelta(minutes=1)
    if change == "after_live_trigger":
        quote = _bank_quote(clock[0], origin="live")
        approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
        assert review_plans.observe_native_bank_quote(store, BANK_GOLD, quote, now=clock[0], queue=False)["state"] == "triggered"
    brief = plan_brief(store, BANK_GOLD, purpose="review")
    visible = json.loads(brief.splitlines()[2])
    assert visible["bank_plan_event_status"] == ("verified_live_posting_trigger" if change == "after_live_trigger"
                                                   else "active_no_verified_trigger")
    if change != "after_live_trigger":
        assert "trigger_observation" not in visible
    saved_state = store.root / ".state/review_plan_BOT-CNY-GOLD.json"
    before = saved_state.read_bytes()
    changed_expiry = expiry + timedelta(minutes=5) if change == "different_expiry" else expiry
    followup = {**_next_posting_spec(changed_expiry), "replaces_plan_id": original["plan_id"],
                "change_reason": "New reviewed evidence changes the memo; keep waiting for the next posting."}
    memo = "Fresh reviewed decision about the new market evidence."
    ctx = decision_evidence.prepare_context(store.root, BANK_GOLD, {"portfolio_summary": "Fresh market evidence"}, model="synthetic")
    raw = {"verdict": "HOLD", "review_plan": followup}
    result = {**raw, "_raw_proposal": raw, "decision_status": "READY", "reasoning_review": {"status": "passed"}}
    parent = decision_evidence.record_decision(store.root, BANK_GOLD, {"cio_memo": memo}, result, {}, context_id=ctx["context_id"])
    decision_evidence.seal_decision_transcript(store.root, parent, memo, publish=True)
    review_plans.persist_decision_plans(store, BANK_GOLD, result, parent["decision_id"])
    posted = result["review_plan_state"]
    if change == "same_active":
        assert saved_state.read_bytes() == before
        assert (posted["plan_id"], posted["created_at"], posted["evidence_id"]) == (
            original["plan_id"], original["created_at"], original["evidence_id"])
    else:
        assert posted["plan_id"] != original["plan_id"] and posted["replaces_plan_id"] == original["plan_id"]
        assert posted["spec"]["expires_at"] == changed_expiry.isoformat() and posted["evidence_id"] == parent["decision_id"]
    assert (store.root / ".evidence/transcripts" / (parent["decision_id"] + ".md")).read_text() == memo


def test_native_research_threshold_reports_only_the_archival_trigger(tmp_path, monkeypatch):
    from openinvest.services import review_plans

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setenv("INVEST_HOME", str(tmp_path))
    monkeypatch.setattr(review_plans, "_now", lambda value=None: value or NOW)
    spec = {**plan(), "conditions": [{"metric": "bank_bid", "op": "<", "value": 365, "unit": "CNY/g"}],
            "expires_at": (NOW + timedelta(days=1)).isoformat()}
    _bound_family_plan(store, spec, {}, symbol=BANK_GOLD, purpose="risk")
    at = NOW + timedelta(minutes=1)
    result = review_plans.observe_native_bank_quote(store, BANK_GOLD, _bank_quote(at), now=at, evidence_mode="research", queue=False)
    assert result["state"] == "triggered" and result.get("notification_id") is None
    visible = json.loads(plan_brief(store, BANK_GOLD, purpose="risk").splitlines()[2])
    assert visible["bank_plan_event_status"] == "archival_research_trigger_only"
    assert visible["trigger_observation"]["evidence_mode"] == "research"


def test_next_bank_posting_requires_a_new_live_quote_and_queues_one_bound_review(tmp_path):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote, observe_quote, plan_notice_current
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    expiry = NOW + timedelta(minutes=15)
    spec = _next_posting_spec(expiry)
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    assert saved["state"] == "active"
    assert observe_quote(store, BANK_GOLD, 370.35, now=NOW + timedelta(seconds=5))["state"] == "active"
    for quoted_at in (NOW - timedelta(minutes=1), NOW):
        previous = _bank_quote(quoted_at, origin="live")
        approve(store.data_root, "native_bank_quote:" + digest(previous), previous)
        assert observe_native_bank_quote(store, BANK_GOLD, previous, now=NOW)["state"] == "active"

    at = NOW + timedelta(minutes=1)
    first = _bank_quote(at, origin="live")  # Same prices. The new posting time is what qualifies.
    with pytest.raises(ValueError, match="approval_missing"):
        observe_native_bank_quote(store, BANK_GOLD, first, now=at)
    approve(store.data_root, "native_bank_quote:" + digest(first), first)
    triggered = observe_native_bank_quote(store, BANK_GOLD, first, now=at)
    assert triggered["state"] == "triggered" and triggered["execution_authorized"] is False
    assert triggered["trigger_observation"]["quote"] == first
    later_at = at + timedelta(minutes=1)
    later = _bank_quote(later_at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(later), later)
    assert observe_native_bank_quote(store, BANK_GOLD, later, now=later_at)["notification_id"] == triggered["notification_id"]
    assert "notification_id" not in observe_native_bank_quote(store, BANK_GOLD, later, now=expiry)
    with NotificationOutbox(store).connection() as db:
        row, = db.execute("SELECT id,payload,expires FROM notifications").fetchall()
    notice = json.loads(row["payload"])
    assert row["id"] == triggered["notification_id"] and row["expires"] == expiry.timestamp()
    assert notice["followup"]["valid_until"] == expiry.timestamp()
    assert notice["plan_bindings"][0]["trigger_observation_sha256"] == digest(triggered["trigger_observation"])
    assert plan_notice_current(store, notice, now=later_at)
    assert not plan_notice_current(store, notice, now=expiry)


def test_next_posting_can_trigger_after_the_earlier_quote_expires(tmp_path, monkeypatch):
    from openinvest.core import decision_evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import observe_native_bank_quote
    from openinvest.utils.market_observation import native_bank_posting_deadline
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: NOW)
    original_quote = _bank_quote(NOW, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(original_quote), original_quote)
    plan = _bound_family_plan(
        store, _next_posting_spec(NOW + timedelta(hours=1)), {"native_bank_quote": original_quote}, symbol=BANK_GOLD,
    )
    assert plan["state"] == "active"

    arrived = NOW + timedelta(minutes=30)
    assert native_bank_posting_deadline(original_quote["observed_at"]) < arrived
    next_quote = _bank_quote(arrived, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(next_quote), next_quote)
    updated = observe_native_bank_quote(store, BANK_GOLD, next_quote, now=arrived)
    assert updated["state"] == "triggered" and updated["plan_id"] == plan["plan_id"]
    assert updated["trigger_observation"]["quote"] == next_quote
    assert "notification_id" in updated and updated["execution_authorized"] is False


def test_conditional_trim_waits_for_one_bound_posting_without_replacing_risk_plan(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import (
        enforce_input_health, prepare_context, record_decision, seal_decision_transcript,
    )
    from openinvest.core import decision_evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services import review_plans
    from openinvest.services.review_plans import _key, observe_native_bank_quote, persist_decision_plans, plan_notice_current
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: NOW)
    monkeypatch.setattr(review_plans, "_now", lambda value=None: value or NOW)
    spec = _next_posting_spec(NOW + timedelta(minutes=15))
    risk = {**plan(), "conditions": [{"metric": "bank_bid", "op": "<=", "value": 365.0, "unit": "CNY/g"}]}
    verdict = {"verdict": "TRIM", "alloc_cny": -1000, "reasoning_review": {"status": "passed"},
               "reassessment_plan": spec, "risk_review_plan": risk,
               "_raw_proposal": {"verdict": "TRIM", "reassessment_plan": spec}}
    health = {"target_symbol": BANK_GOLD}
    enforce_input_health(verdict, health)
    enforce_input_health(verdict, health)  # Direct forwards the verdict through persistence twice.
    assert verdict["alloc_cny"] == 0 and verdict["decision_status"] == "REVIEW_REQUIRED"
    assert not decision_evidence.advice_qualified(verdict)
    context = prepare_context(store.root, BANK_GOLD, {}, model="synthetic")
    parent = record_decision(store.root, BANK_GOLD, {}, verdict, health, context_id=context["context_id"],
                             defer_generation=True)
    seal_decision_transcript(store.root, parent, "Synthetic provisional direction", publish=True)
    persist_decision_plans(store, BANK_GOLD, verdict, parent["decision_id"])
    pending = verdict["reassessment_plan_state"]
    assert pending["state"] == "active" and pending["execution_authorized"] is False
    assert verdict["risk_review_plan_state"]["purpose"] == "risk"
    assert not decision_evidence.current_decision(store.root, parent, BANK_GOLD, purpose="execution")
    assert not decision_evidence.current_decision(store.root, parent, BANK_GOLD, purpose="display")
    assert decision_evidence.current_decision(store.root, parent, BANK_GOLD, purpose="prior_context")

    old = _bank_quote(NOW, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(old), old)
    observe_native_bank_quote(store, BANK_GOLD, old, now=NOW, queue=False)
    assert store.state_get(_key(BANK_GOLD, "reassessment"))["state"] == "active"

    at = NOW + timedelta(minutes=1)
    first = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(first), first)
    observe_native_bank_quote(store, BANK_GOLD, first, now=at)
    observe_native_bank_quote(store, BANK_GOLD, first, now=at)
    with NotificationOutbox(store).connection() as db:
        notices = [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM notifications")]
    assert len(notices) == 2
    by_purpose = {notice["plan_bindings"][0]["purpose"]: notice for notice in notices}
    reassessment = by_purpose["reassessment"]
    assert reassessment["followup"]["next_bank_posting"] is True
    assert reassessment["plan_causes"] == [[pending["plan_id"], "triggered"]]
    receipt = NotificationOutbox(store).receipt(reassessment["notification_id"])
    assert {channel["status"] for channel in receipt["channels"].values()} == {"disabled"}
    assert plan_notice_current(store, reassessment, now=at)
    assert by_purpose["risk"]["followup"]["valid_until"] > reassessment["followup"]["valid_until"]
    changed = {**spec, "replaces_plan_id": pending["plan_id"], "expires_at": (at + timedelta(hours=1)).isoformat()}
    rejected = update_plan(store, BANK_GOLD, changed, now=at, purpose="reassessment")
    assert rejected["plan_id"] == pending["plan_id"] and rejected["last_error"] == "reassessment_already_registered_for_bank_session"
    assert plan_notice_current(store, reassessment, now=at)


@pytest.mark.parametrize("case", ["same", "newer", "older", "missing_quote", "unbound", "failed_review", "own_request"])
@pytest.mark.parametrize("purpose", ["review", "reassessment"])
def test_next_posting_suppression_requires_a_sealed_independent_review_of_the_trigger(tmp_path, monkeypatch, case, purpose):
    from openinvest.core import decision_evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services import agent_queue, review_plans
    from openinvest.services.notification_outbox import NotificationOutbox
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    clock = [NOW]
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: clock[0])
    monkeypatch.setattr(agent_queue, "_now", lambda: clock[0])
    monkeypatch.setattr(review_plans, "_now", lambda at=None: at or clock[0])
    spec = _next_posting_spec(NOW + timedelta(minutes=15))
    if purpose == "review":
        _bound_family_plan(store, spec, {}, symbol=BANK_GOLD, now=NOW)
    else:
        conditional = {"verdict": "TRIM", "alloc_cny": -1000, "reasoning_review": {"status": "passed"},
                       "reassessment_plan": spec, "_raw_proposal": {"verdict": "TRIM", "reassessment_plan": spec}}
        health = {"target_symbol": BANK_GOLD}
        decision_evidence.enforce_input_health(conditional, health)
        before = decision_evidence.prepare_context(store.root, BANK_GOLD, {}, model="synthetic")
        first = decision_evidence.record_decision(store.root, BANK_GOLD, {}, conditional, health,
                                                  context_id=before["context_id"])
        review_plans.persist_decision_plans(store, BANK_GOLD, conditional, first["decision_id"])

    trigger_at = NOW + timedelta(minutes=2)
    clock[0] = trigger_at
    trigger = _bank_quote(trigger_at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(trigger), trigger)
    record = review_plans.observe_native_bank_quote(store, BANK_GOLD, trigger, queue=case != "same")
    assert record["state"] == "triggered"
    notice = None
    if case != "same":
        with NotificationOutbox(store).connection() as db:
            row, = db.execute("SELECT payload FROM notifications").fetchall()
        notice = json.loads(row["payload"])
        assert review_plans.plan_notice_current(store, notice, now=clock[0])

    brief = review_plans.plan_brief(store, BANK_GOLD)
    inputs = {}
    if case != "unbound":
        inputs.update(source_plan_refs=brief.plan_refs, source_plan_bindings=brief.plan_bindings)
    if case == "own_request":
        source = {key: notice[key] for key in ("plan_scope", "plan_symbol", "plan_causes", "plan_bindings")}
        agent_queue.enqueue_committee(
            [BANK_GOLD], [], "Reassess after the posting", memory_root=store.root,
            plan_source=source, valid_until=notice["followup"]["valid_until"],
            source_notification_id=notice["notification_id"],
        )
        inputs["trigger_requests"] = agent_queue.bind_context_requests(
            store.root, BANK_GOLD, "", clock[0].isoformat(), source_plan_bindings=brief.plan_bindings)
        assert len(inputs["trigger_requests"]) == 1
    clock[0] += timedelta(minutes=1)
    if case != "missing_quote":
        observed_at = trigger_at
        if case == "older":
            observed_at -= timedelta(minutes=1)
        elif case == "newer":
            observed_at = clock[0]
        quote = _bank_quote(observed_at, origin="live")
        approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
        inputs["native_bank_quote"] = quote
    context = decision_evidence.prepare_context(store.root, BANK_GOLD, inputs, model="synthetic")
    review = "failed" if case == "failed_review" else "passed"
    candidate = {"verdict": "HOLD", "decision_status": "READY", "reasoning_review": {"status": review}}
    latest = decision_evidence.record_decision(store.root, BANK_GOLD, {}, candidate, {},
                                               context_id=context["context_id"], defer_generation=True)
    decision_evidence.seal_decision_transcript(store.root, latest, "Reviewed the new bank posting.", publish=True)
    repeat = review_plans.observe_native_bank_quote(store, BANK_GOLD, trigger, now=clock[0])
    suppressed = case in {"same", "newer"}
    assert ("notification_id" not in repeat) == suppressed
    if notice:
        assert review_plans.plan_notice_current(store, notice, now=clock[0]) is not suppressed
    else:
        assert not (store.data_root / "db/notification_outbox.sqlite").exists()


def test_bank_reassessment_does_not_mask_independent_factual_issue(monkeypatch):
    from openinvest.core import decision_evidence
    from openinvest.core.committee.reasoning_quality import apply_review

    monkeypatch.setattr(decision_evidence, "utc_now", lambda: NOW)
    spec = _next_posting_spec(NOW + timedelta(minutes=15))
    verdict = {"verdict": "TRIM", "alloc_cny": -1000, "reassessment_plan": spec,
               "_raw_proposal": {"verdict": "TRIM", "reassessment_plan": spec}}
    apply_review(verdict, {"status": "needs_review", "issues": [{"blocking": False}]})
    decision_evidence.enforce_input_health(verdict, {"target_symbol": BANK_GOLD})

    assert verdict["qualification_reason"] == "reasoning_needs_review"
    assert verdict["alloc_cny"] == 0
    assert not decision_evidence.review_plan_parent_qualified(verdict, "reassessment")


def test_newer_bank_quote_does_not_extend_the_triggering_request_deadline(tmp_path, monkeypatch):
    from openinvest.core import decision_evidence as evidence
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services import agent_queue, review_plans
    from openinvest.services.notification_outbox import NotificationOutbox, decision_quality_payload
    from openinvest.utils.market_observation import native_bank_posting_deadline
    from tests.integrity_helpers import approve

    observed = datetime(2026, 11, 6, 11, 58, tzinfo=timezone.utc)
    expiry = observed + timedelta(minutes=1)
    clock = {"now": observed - timedelta(minutes=30)}
    monkeypatch.setattr(evidence, "utc_now", lambda: clock["now"])
    monkeypatch.setattr(agent_queue, "_now", lambda: clock["now"])
    monkeypatch.setattr(review_plans, "_now", lambda value=None: value or clock["now"])
    store = MemoryStore(tmp_path / "memory")
    _bound_family_plan(store, _next_posting_spec(expiry), {"event_brief": ""}, symbol=BANK_GOLD, now=clock["now"])

    clock["now"] = observed
    original = _bank_quote(observed, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(original), original)
    observed_plan = review_plans.observe_native_bank_quote(store, BANK_GOLD, original, now=observed)
    notice_id = observed_plan["notification_id"]
    with NotificationOutbox(store).connection() as db:
        notice = json.loads(db.execute("SELECT payload FROM notifications WHERE id=?", (notice_id,)).fetchone()[0])
    source = {key: notice[key] for key in ("plan_scope", "plan_symbol", "plan_causes", "plan_bindings")}
    agent_queue.enqueue_committee([BANK_GOLD], [], "next bank posting", plan_source=source,
                                  valid_until=notice["followup"]["valid_until"], memory_root=store.root,
                                  source_notification_id=notice_id)

    clock["now"] = observed + timedelta(seconds=20)
    latest = _bank_quote(clock["now"], origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(latest), latest)
    brief = review_plans.plan_brief(store, BANK_GOLD, purpose="review")
    bindings = agent_queue.bind_context_requests(store.root, BANK_GOLD, "", clock["now"].isoformat(),
                                                 source_plan_bindings=brief.plan_bindings)
    assert len(bindings) == 1 and bindings[0]["valid_until"] == expiry.timestamp()
    context = evidence.prepare_context(store.root, BANK_GOLD, {
        "trigger_requests": bindings, "source_plan_refs": brief.plan_refs,
        "source_plan_bindings": brief.plan_bindings, "native_bank_quote": latest,
    })
    ident = context["context_id"]
    assert evidence.load_context(store.root, ident, BANK_GOLD, now=expiry - timedelta(microseconds=1))
    verdict = {"verdict": "HOLD", "decision_status": "READY", "reasoning_review": {"status": "passed"}}
    decision = evidence.record_decision(store.root, BANK_GOLD, {}, verdict, {}, context_id=ident, defer_generation=True)
    evidence.seal_decision_transcript(store.root, decision, "Synthetic bound review.", publish=True)
    assert evidence.current_decision(store.root, decision, BANK_GOLD, purpose="completion")

    clock["now"] = expiry
    assert expiry < native_bank_posting_deadline(latest["observed_at"])
    with pytest.raises(ValueError, match="bound bank review window ended"):
        evidence.load_context(store.root, ident, BANK_GOLD, now=expiry)
    assert not evidence.current_decision(store.root, decision, BANK_GOLD, purpose="display")
    assert agent_queue.acknowledge_context_decision(store.root, ident, decision["decision_id"]) == 0
    monkeypatch.setattr(evidence, "current_decision", lambda *args, **kwargs: True)
    assert agent_queue.acknowledge_context_decision(store.root, ident, decision["decision_id"]) == 0

    late_verdict = {**verdict, "verdict": "BUY", "alloc_cny": 200, "confidence": 0.7}
    late_health = {}
    monkeypatch.delenv("INVEST_TEST_ISOLATED", raising=False)
    late = evidence.record_decision(store.root, BANK_GOLD, {"verdict": "BUY"}, late_verdict, late_health,
                                     context_id=ident, defer_generation=True, prepared_context=context)
    assert late_verdict["decision_status"] == "DATA_UNTRUSTED" and late_verdict["alloc_cny"] == 0
    assert late_verdict["hold_reason"] == "bound_bank_review_expired"
    assert late_verdict["_original_verdict"] == "BUY" and late_verdict["_original_alloc"] == 200
    assert "bound bank review window ended" in late_health["context_error"]
    quality = decision_quality_payload(late, store=store)
    assert "台银自动复核超过原请求的有效窗口" in quality["plain"]
    assert "BUY" not in quality["plain"] and "200" not in quality["plain"]


@pytest.mark.parametrize("past", ["listing_close", "plan_expiry"])
def test_late_processing_cannot_trigger_a_next_posting_review(tmp_path, past):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    close = NOW.replace(hour=12, minute=0)
    processed = close if past == "listing_close" else close - timedelta(minutes=1)
    plan_end = close + timedelta(hours=1) if past == "listing_close" else processed
    saved = _bound_family_plan(store, _next_posting_spec(plan_end), {"event_brief": ""}, symbol=BANK_GOLD)
    quote = _bank_quote(processed - timedelta(minutes=1), origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    result = observe_native_bank_quote(store, BANK_GOLD, quote, now=processed)
    assert result["plan_id"] == saved["plan_id"]
    assert result["state"] == ("expired" if past == "plan_expiry" else "active")
    assert "trigger_observation" not in result and "notification_id" not in result
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()


def test_next_posting_can_replace_a_triggered_price_plan_without_reusing_its_quote(tmp_path):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    spec = plan()
    spec["conditions"] = [{"metric": "bank_ask", "op": "<=", "value": 370.35, "unit": "CNY/g"}]
    initial = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    at = NOW + timedelta(minutes=1)
    first = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(first), first)
    old = observe_native_bank_quote(store, BANK_GOLD, first, now=at, queue=False)
    assert old["state"] == "triggered" and old["plan_id"] == initial["plan_id"]

    next_spec = {**_next_posting_spec(at + timedelta(minutes=20)), "replaces_plan_id": old["plan_id"]}
    refused = update_plan(store, BANK_GOLD, next_spec, now=at)
    assert refused["plan_id"] == old["plan_id"] and refused["state"] == "triggered"
    brief = plan_brief(store, BANK_GOLD)
    successor = _bound_family_plan(store, next_spec, {"event_brief": "", "source_plan_refs": brief.plan_refs,
                "source_plan_bindings": brief.plan_bindings}, symbol=BANK_GOLD, now=at)
    assert successor["state"] == "active" and successor["replaces_plan_id"] == old["plan_id"]
    assert observe_native_bank_quote(store, BANK_GOLD, first, now=at)["state"] == "active"
    later_at = at + timedelta(minutes=1)
    second = _bank_quote(later_at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(second), second)
    observed = observe_native_bank_quote(store, BANK_GOLD, second, now=later_at)
    assert observed["plan_id"] == successor["plan_id"] and observed["trigger_observation"]["quote"] == second


def test_expiring_next_posting_request_does_not_shorten_an_independent_risk_review(tmp_path):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    first_deadline = NOW + timedelta(minutes=10)
    _bound_family_plan(store, _next_posting_spec(first_deadline), {"event_brief": ""}, symbol=BANK_GOLD)
    risk_spec = plan()
    risk_spec["conditions"] = [{"metric": "bank_bid", "op": "<=", "value": 365.0, "unit": "CNY/g"}]
    _bound_family_plan(store, risk_spec, {"event_brief": ""}, symbol=BANK_GOLD, purpose="risk")
    at = NOW + timedelta(minutes=1)
    quote = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    observe_native_bank_quote(store, BANK_GOLD, quote, now=at)
    observe_native_bank_quote(store, BANK_GOLD, quote, now=first_deadline)

    with NotificationOutbox(store).connection() as db:
        notices = [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM notifications")]
    deadlines = {notice["plan_bindings"][0]["purpose"]: notice["followup"]["valid_until"] for notice in notices}
    assert len(notices) == 2 and all(len(n["plan_bindings"]) == 1 for n in notices)
    assert deadlines["review"] == first_deadline.timestamp() < deadlines["risk"]


def test_next_posting_cannot_use_the_last_analysis_slot_ahead_of_pending_risk(tmp_path, monkeypatch):
    from openinvest.core.config import set_config_override
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.analysis_dispatch import dispatch_followups
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": BANK_GOLD}]}, "")
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    set_config_override({"event": {"enabled": True, "committee_daily_cap": 1}})
    _bound_family_plan(store, _next_posting_spec(NOW + timedelta(minutes=20)), {"event_brief": ""}, symbol=BANK_GOLD)
    risk_spec = {**plan(), "conditions": [{"metric": "bank_bid", "op": "<=", "value": 365.0, "unit": "CNY/g"}]}
    _bound_family_plan(store, risk_spec, {"event_brief": ""}, symbol=BANK_GOLD, purpose="risk")
    at = NOW + timedelta(minutes=1)
    quote = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    observe_native_bank_quote(store, BANK_GOLD, quote, now=at)
    box = NotificationOutbox(store)
    with box.connection() as db:
        ids = {json.loads(row["payload"])["plan_bindings"][0]["purpose"]: row["id"]
               for row in db.execute("SELECT id,payload FROM notifications")}

    assert dispatch_followups(box, now=at, only_id=ids["review"])[0]["analysis_status"] == "deferred"
    assert dispatch_followups(box, now=at, only_id=ids["risk"])[0]["analysis_status"] == "queued"
    assert dispatch_followups(box, now=at, only_id=ids["review"])[0]["analysis_status"] == "deferred"
    with box.connection() as db:
        states = {row["notification_id"]: row["status"] for row in db.execute("SELECT notification_id,status FROM followups")}
    assert states == {ids["risk"]: "queued", ids["review"]: "pending"}


def test_next_posting_which_expires_during_preparation_never_submits(tmp_path, monkeypatch):
    from openinvest.core.config import set_config_override
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services import analysis_dispatch, agent_queue
    from openinvest.services.event_trigger import reserve_analysis
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": BANK_GOLD}]}, "")
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    set_config_override({"event": {"enabled": True, "committee_daily_cap": 1}})
    arrival = NOW + timedelta(minutes=1)
    expiry = arrival + timedelta(seconds=10)
    _bound_family_plan(store, _next_posting_spec(expiry), {"event_brief": ""}, symbol=BANK_GOLD)
    quote = _bank_quote(arrival, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    result = observe_native_bank_quote(store, BANK_GOLD, quote, now=arrival)

    started = analysis_dispatch._begin_dispatch
    elapsed = 0.0

    def slow_preparation(*args, **kwargs):
        nonlocal elapsed
        outcome = started(*args, **kwargs)
        elapsed = 10.0
        return outcome

    monkeypatch.setattr(analysis_dispatch, "_begin_dispatch", slow_preparation)
    monkeypatch.setattr(analysis_dispatch.time, "monotonic", lambda: elapsed)
    box = NotificationOutbox(store)
    assert analysis_dispatch.dispatch_followups(box, now=arrival, only_id=result["notification_id"]) == [
        {"committee_symbols": [], "committee_task_id": None, "analysis_status": "expired"}
    ]
    assert agent_queue._read("committees.jsonl", store.root) == []
    with box.connection() as db:
        state = db.execute("SELECT status,error,task_id FROM followups").fetchone()
    assert tuple(state) == ("expired", "analysis_window_expired", None)
    assert reserve_analysis(store, [(BANK_GOLD, 3)], now=expiry) == [BANK_GOLD]


def test_new_risk_arriving_during_next_posting_dispatch_gets_the_unspent_slot(tmp_path, monkeypatch):
    from openinvest.core.config import set_config_override
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services import analysis_dispatch, agent_queue
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": BANK_GOLD}]}, "")
    monkeypatch.setenv("INVEST_REASONING_BY", "agent")
    set_config_override({"event": {"enabled": True, "committee_daily_cap": 1}})
    arrival = NOW + timedelta(minutes=1)
    _bound_family_plan(store, _next_posting_spec(arrival + timedelta(minutes=10)),
                       {"event_brief": ""}, symbol=BANK_GOLD)
    risk_spec = {**plan(), "conditions": [{"metric": "bank_bid", "op": "<", "value": 364.0, "unit": "CNY/g"}]}
    _bound_family_plan(store, risk_spec, {"event_brief": ""}, symbol=BANK_GOLD, purpose="risk")
    quote = _bank_quote(arrival, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    result = observe_native_bank_quote(store, BANK_GOLD, quote, now=arrival)
    box = NotificationOutbox(store)
    real_begin = analysis_dispatch._begin_dispatch
    age = 0.0
    risk_time = arrival + timedelta(seconds=1)

    def prepare_with_price_drop(*args, **kwargs):
        nonlocal age
        done = real_begin(*args, **kwargs)
        age = 1.0
        risk_quote = {**_bank_quote(risk_time, origin="live"), "bid": 362.0}
        approve(store.data_root, "native_bank_quote:" + digest(risk_quote), risk_quote)
        observe_native_bank_quote(store, BANK_GOLD, risk_quote, now=risk_time)
        return done

    monkeypatch.setattr(analysis_dispatch.time, "monotonic", lambda: age)
    with monkeypatch.context() as ctx:
        ctx.setattr(analysis_dispatch, "_begin_dispatch", prepare_with_price_drop)
        status, = analysis_dispatch.dispatch_followups(box, now=arrival, only_id=result["notification_id"])
    assert status["analysis_status"] == "deferred"
    assert agent_queue._read("committees.jsonl", store.root) == []
    with box.connection() as db:
        risk_id, = [row["id"] for row in db.execute("SELECT id,payload FROM notifications")
                    if json.loads(row["payload"])["plan_bindings"][0]["purpose"] == "risk"]
    assert analysis_dispatch.dispatch_followups(box, now=risk_time, only_id=risk_id)[0]["analysis_status"] == "queued"


@pytest.mark.parametrize("revoke_before_trigger", [True, False])
def test_native_bank_plan_survives_rotation_but_not_revoked_parent_tape(tmp_path, revoke_before_trigger):
    from openinvest.core.evidence_eligibility import Eligibility, digest
    from openinvest.services.notification_outbox import NotificationOutbox
    from openinvest.services.review_plans import observe_native_bank_quote, plan_notice_current, plan_qualification
    from tests.test_evidence_eligibility import approve
    from tests.test_native_bank_decision_input import _prepared_tape_inputs, _tape, _write_tape

    store = MemoryStore(tmp_path / "memory")
    tape = _tape(NOW)
    tape_id = _write_tape(store, tape)
    spec = plan(367.40)
    spec["conditions"][0]["unit"] = "CNY/g"
    saved = _bound_family_plan(store, spec, _prepared_tape_inputs(store, NOW), symbol=BANK_GOLD)
    assert plan_qualification(store, BANK_GOLD, saved)["allowed"]

    at = NOW + timedelta(days=2)
    assert at > datetime.fromisoformat(tape["valid_until"])
    _write_tape(store, _tape(at))
    assert plan_qualification(store, BANK_GOLD, saved)["allowed"]

    quote = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    if not revoke_before_trigger:
        triggered = observe_native_bank_quote(store, BANK_GOLD, quote, now=at)
        assert triggered["state"] == "triggered" and triggered["notification_id"]
        with NotificationOutbox(store).connection() as db:
            payload = json.loads(db.execute("SELECT payload FROM notifications").fetchone()[0])
        assert plan_notice_current(store, payload)

    Eligibility(store.data_root).revoke(tape_id, "synthetic parent evidence withdrawal")
    assert plan_qualification(store, BANK_GOLD, saved)["detail"] == "parent_native_bank_tape_unqualified"
    if revoke_before_trigger:
        result = observe_native_bank_quote(store, BANK_GOLD, quote, now=at)
        assert result["state"] == "active" and "notification_id" not in result
    else:
        assert not plan_notice_current(store, payload)
        assert store.state_get("review_plan_" + BANK_GOLD)["state"] == "triggered"


@pytest.mark.parametrize("logic", ["all", "any"])
@pytest.mark.parametrize("metric,unit", [
    ("vix", "points"), ("rsi", "points"),
    ("price_vs_ma20_pct", "percent"), ("price_vs_ma120_pct", "percent"),
])
def test_native_bank_plan_rejects_unmonitored_conditions(tmp_path, logic, metric, unit):
    from openinvest.services.review_plans import validate_plan

    store = MemoryStore(tmp_path / "memory")
    spec = {**plan(367.40), "logic": logic}
    spec["conditions"][0]["unit"] = "CNY/g"
    spec["conditions"].append({"metric": metric, "op": ">=", "value": 5, "unit": unit})
    with pytest.raises(ValueError, match="native_bank_plan_metric_unavailable"):
        validate_plan(spec, NOW, BANK_GOLD)
    result = update_plan(store, BANK_GOLD, spec, now=NOW)
    assert result["last_error"] == "native_bank_plan_metric_unavailable"
    assert "plan_id" not in result

    # Other instruments still consume these indicators in their standard path.
    spec["conditions"][0]["unit"] = "USD/oz"
    assert validate_plan(spec, NOW, "GC=F")["conditions"] == spec["conditions"]


@pytest.mark.parametrize(("metric", "op", "crossed_prices"), [
    ("bank_ask", "<=", {"bid": 364.95, "ask": 367.25}),
    ("bank_bid", ">=", {"bid": 368.25, "ask": 370.35}),
])
def test_native_bank_plan_observes_the_selected_side(tmp_path, metric, op, crossed_prices):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import observe_native_bank_quote, observe_quote, validate_plan
    from tests.test_evidence_eligibility import approve

    store = MemoryStore(tmp_path / "memory")
    spec = plan(368.00)
    spec["conditions"][0].update(metric=metric, op=op, unit="CNY/g")
    with pytest.raises(ValueError, match="bank_side_metric_requires_native_bank_product"):
        validate_plan(spec, NOW, "GC=F")
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    at = NOW + timedelta(days=1)
    quote = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    assert observe_native_bank_quote(store, BANK_GOLD, quote, now=at)["state"] == "active"
    assert observe_quote(store, BANK_GOLD, crossed_prices[metric.removeprefix("bank_")], now=at)["state"] == "active"

    later = at + timedelta(minutes=1)
    hit = {**_bank_quote(later, origin="live"), **crossed_prices}
    approve(store.data_root, "native_bank_quote:" + digest(hit), hit)
    outcome = observe_native_bank_quote(store, BANK_GOLD, hit, now=later)
    assert outcome["plan_id"] == saved["plan_id"]
    assert outcome["state"] == "triggered" and not outcome["execution_authorized"]
    assert outcome["trigger_observation"]["quote"] == hit


@pytest.mark.parametrize("logic", ["all", "any"])
def test_existing_unmonitored_native_bank_plan_is_retired_with_evidence(tmp_path, logic):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services import review_plans
    from tests.test_evidence_eligibility import approve

    store = MemoryStore(tmp_path / "memory")
    spec = {**plan(367.40), "logic": logic}
    spec["conditions"][0]["unit"] = "CNY/g"
    spec["conditions"].append({"metric": "rsi", "op": ">=", "value": 50, "unit": "points"})
    # Reproduce an older writer's on-disk state; the current validator must remain active.
    from openinvest.core.decision_evidence import _write_once, prepare_context, record_decision

    context = prepare_context(store.root, BANK_GOLD, {})
    verdict = {"verdict": "HOLD", "decision_status": "READY", "reasoning_review": {"status": "passed"}, "review_plan": spec}
    parent = record_decision(store.root, BANK_GOLD, {}, verdict, {}, context_id=context["context_id"])
    saved = {
        "symbol": BANK_GOLD, "purpose": "review", "plan_id": "b" * 32, "evidence_id": parent["decision_id"],
        "created_at": NOW.isoformat(), "changed_at": NOW.isoformat(), "state": "active",
        "spec": {**spec, "intent": "review_only"}, "execution_authorized": False, "alerts": [],
    }
    store.state_set(review_plans._key(BANK_GOLD, "review"), saved)
    sealed = store.root / ".evidence/review_plans" / (saved["plan_id"] + ".json")
    _write_once(sealed, review_plans._plan_payload(saved))
    original = sealed.read_bytes()
    assert review_plans.plan_qualification(store, BANK_GOLD, saved)["detail"] == "native_bank_plan_metric_unavailable"

    at = NOW + timedelta(days=1)
    quote = _bank_quote(at, origin="live")
    approve(store.data_root, "native_bank_quote:" + digest(quote), quote)
    result = review_plans.observe_native_bank_quote(store, BANK_GOLD, quote, now=at)
    assert result["state"] == "retired_audit_only" and result["plan_id"] == saved["plan_id"]
    assert result["spec"] == saved["spec"]
    assert not result["execution_authorized"] and "notification_id" not in result
    assert [item["kind"] for item in result["alerts"]] == ["invalid_plan"]
    assert review_plans.observe_native_bank_quote(store, BANK_GOLD, quote, now=at) == result
    assert any("native_bank_plan_metric_unavailable" in row["text"] for row in findings(store.root))
    assert "旧生成计划只供审计" in plan_brief(store, BANK_GOLD)

    replacement = {**plan(367.40), "replaces_plan_id": saved["plan_id"], "change_reason": "use available price"}
    replacement["conditions"][0]["unit"] = "CNY/g"
    new = update_plan(store, BANK_GOLD, replacement, now=at)
    assert new["state"] == "active" and new["replaces_plan_id"] == saved["plan_id"]
    assert sealed.read_bytes() == original


@pytest.mark.parametrize("metric", ["quote_price", "price_cny_per_gram"])
def test_native_bank_gold_hold_plan_observes_midpoint_once_in_research(tmp_path, monkeypatch, metric):
    from openinvest.services.review_plans import (
        observe_native_bank_quote, observe_quote, plan_qualification, queue_plan_reviews,
    )
    monkeypatch.setenv("INVEST_HOME", str(tmp_path))
    monkeypatch.setenv("INVEST_TEST_ISOLATED", "1")
    store = MemoryStore(tmp_path / "memory")
    spec = plan(367.40)
    spec["conditions"][0].update(metric=metric, unit="CNY/g")
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    at = NOW + timedelta(days=1)

    assert observe_quote(store, BANK_GOLD, 370.35, now=at)["state"] == "active"
    assert update_plan(store, BANK_GOLD, observations={metric: {"value": 370.35, "unit": "CNY/g"}},
                       now=at)["state"] == "active"
    late_receipt = _bank_quote(NOW - timedelta(minutes=1))
    late_receipt["received_at"] = NOW.isoformat()
    assert observe_native_bank_quote(store, BANK_GOLD, late_receipt, now=NOW,
                                     evidence_mode="research")["state"] == "active"
    below = {**_bank_quote(at), "bid": 364.40, "ask": 370.35}
    assert observe_native_bank_quote(store, BANK_GOLD, below, now=at,
                                     evidence_mode="research")["state"] == "active"

    quote = _bank_quote(at)
    triggered = observe_native_bank_quote(store, BANK_GOLD, quote, now=at, evidence_mode="research")
    assert triggered["plan_id"] == saved["plan_id"]
    assert triggered["state"] == "triggered" and not triggered["execution_authorized"]
    assert triggered["trigger_observation"] == {
        "quote": quote, "evidence_mode": "research", "midpoint_cny_per_gram": 367.65,
    }
    assert observe_native_bank_quote(store, BANK_GOLD, quote, now=at, evidence_mode="research") == triggered
    assert [a["kind"] for a in triggered["alerts"]] == ["conditions_met"]
    brief = plan_brief(store, BANK_GOLD, purpose="review")
    assert '"state": "triggered"' in brief and '"midpoint_cny_per_gram": 367.65' in brief
    parsed = json.loads(brief.splitlines()[2])
    assert parsed["condition_price_implications"]["ask_lower_bound_before_fees"]["value"] == "367.4"
    assert parsed["spec"] == triggered["spec"]
    assert "condition_price_implications" not in store.state_get("review_plan_" + BANK_GOLD)
    assert queue_plan_reviews(store, BANK_GOLD, [triggered], now=at) is None
    assert not (store.data_root / "db/notification_outbox.sqlite").exists()

    broken = {k: v for k, v in triggered.items() if k != "trigger_observation"}
    assert not plan_qualification(store, BANK_GOLD, broken)["allowed"]
    assert update_plan(store, "SYNTHETIC", spec, now=NOW).get("plan_id") is None


@pytest.mark.parametrize("change", [
    {"bid": False}, {"bid": 371.0}, {"ask": "370.35"}, {"ask": float("inf")},
    {"source_id": "gold_cny_per_gram"}, {"symbol": "GC=F"}, {"currency": "USD"},
    {"unit": "oz"}, {"snapshot_sha256": "unverified"}, {"origin": "live"},
    {"observed_at": (NOW - timedelta(minutes=26)).isoformat()},
    {"received_at": (NOW + timedelta(seconds=1)).isoformat()},
    {"received_at": (NOW - timedelta(seconds=1)).isoformat()},
])
def test_native_bank_gold_rejects_bad_evidence(tmp_path, monkeypatch, change):
    from openinvest.services.review_plans import observe_native_bank_quote
    monkeypatch.setenv("INVEST_HOME", str(tmp_path))
    monkeypatch.setenv("INVEST_TEST_ISOLATED", "1")
    store = MemoryStore(tmp_path / "memory")
    with pytest.raises(ValueError, match="native_bank_quote_"):
        observe_native_bank_quote(store, BANK_GOLD, {**_bank_quote(NOW), **change},
                                  now=NOW, evidence_mode="research")


def test_native_bank_gold_requires_approved_source_and_plan(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from openinvest.core.evidence_eligibility import Eligibility, digest
    from openinvest.services.review_plans import (
        observe_native_bank_quote, observe_prepared_market, plan_notice_current, plan_qualification, queue_plan_reviews,
    )
    from tests.integrity_helpers import approve

    store = MemoryStore(tmp_path / "memory")
    spec = plan(367.40)
    spec["conditions"][0]["unit"] = "CNY/g"
    unbound = update_plan(store, BANK_GOLD, spec, evidence_id="unsealed", now=NOW, purpose="risk")
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    at = NOW + timedelta(days=1)
    quote = _bank_quote(at, origin="live")
    with pytest.raises(ValueError, match="approval_missing"):
        observe_native_bank_quote(store, BANK_GOLD, quote, now=at)
    with pytest.raises(ValueError, match="research_scope_required"):
        observe_native_bank_quote(store, BANK_GOLD, _bank_quote(at), now=at, evidence_mode="research")
    key = "native_bank_quote:" + digest(quote)
    approve(store.data_root, key, quote)
    with pytest.raises(ValueError, match="approval_missing"):
        observe_native_bank_quote(store, BANK_GOLD, {**quote, "bid": 364.90}, now=at)

    monkeypatch.setattr("openinvest.services.review_plans._now", lambda now=None: now or at)
    observe_prepared_market(store, BANK_GOLD, SimpleNamespace(attrs={"native_bank_quote": quote}))
    triggered = store.state_get("review_plan_" + BANK_GOLD)
    assert triggered["plan_id"] == saved["plan_id"] and triggered["state"] == "triggered"
    assert store.state_get("review_plan_risk_" + BANK_GOLD) == unbound
    assert plan_qualification(store, BANK_GOLD, triggered)["allowed"]
    notice_id = queue_plan_reviews(store, BANK_GOLD, [triggered], now=at)
    with sqlite3.connect(store.data_root / "db/notification_outbox.sqlite") as db:
        payload = json.loads(db.execute("SELECT payload FROM notifications WHERE id = ?", (notice_id,)).fetchone()[0])
    assert payload["plan_bindings"][0]["trigger_observation_sha256"] == digest(triggered["trigger_observation"])
    assert plan_notice_current(store, payload)

    other_quote = {**quote, "bid": 365.05}
    approve(store.data_root, "native_bank_quote:" + digest(other_quote), other_quote)
    alternate = {**triggered, "trigger_observation": {
        "quote": other_quote, "evidence_mode": "live", "midpoint_cny_per_gram": 367.70,
    }}
    store.state_set("review_plan_" + BANK_GOLD, alternate)
    assert plan_qualification(store, BANK_GOLD, alternate)["allowed"]
    assert not plan_notice_current(store, payload)

    store.state_set("review_plan_" + BANK_GOLD, triggered)
    Eligibility(store.data_root).revoke(key, "Unverified source")
    assert not plan_qualification(store, BANK_GOLD, triggered)["allowed"]
    assert queue_plan_reviews(store, BANK_GOLD, [triggered], now=at) is None


def test_archival_bank_replay_does_not_advance_a_live_parent_even_if_mislocated(tmp_path, monkeypatch):
    from openinvest.core.evidence_eligibility import digest
    from openinvest.services.review_plans import observe_native_bank_quote, plan_qualification

    monkeypatch.setenv("INVEST_HOME", str(tmp_path))
    monkeypatch.setenv("INVEST_TEST_ISOLATED", "1")
    store = MemoryStore(tmp_path / "memory")
    spec = plan(367.40)
    spec["conditions"][0]["unit"] = "CNY/g"
    saved = _bound_family_plan(store, spec, {"event_brief": ""}, symbol=BANK_GOLD)
    parent_file = store.root / ".evidence" / "decisions" / (saved["evidence_id"] + ".json")
    envelope = json.loads(parent_file.read_text())
    envelope["payload"]["origin"] = "prospective"
    envelope["sha256"] = digest(envelope["payload"])
    parent_file.write_text(json.dumps(envelope))
    assert plan_qualification(store, BANK_GOLD, saved)["allowed"]
    for at in (NOW + timedelta(days=1), NOW + timedelta(days=8)):
        assert observe_native_bank_quote(store, BANK_GOLD, _bank_quote(at), now=at,
                                         evidence_mode="research") == saved


def test_second_generation_plan_cannot_wash_a_revoked_original_event(tmp_path,monkeypatch,reviewed_event_storage):
    from openinvest.db.event_store import EventStore
    from openinvest.core.runner.event_format import EventBrief
    from openinvest.core.memory_store import append_jsonl
    from openinvest.services.review_plans import plan_qualification
    monkeypatch.setattr('openinvest.core.decision_evidence.code_version',lambda:'synthetic-version')
    store=MemoryStore(tmp_path/'memory');database=EventStore(str(tmp_path/'db/events.db'))
    _,eid=database.upsert_event({'one_line_claim':'Original observed port closure','stance':'risk','severity':'high','affected_symbols':['SYNTHETIC']})
    version=database.get_event(eid)['_version_id'];database.conn.close()
    first=_bound_family_plan(store,plan(876.54321),{'event_brief':EventBrief('Original observed port closure',{eid:version})})
    brief=plan_brief(store,'SYNTHETIC')
    second=_bound_family_plan(store,{**plan(876.54321),'expires_at':(NOW+timedelta(days=8)).isoformat(),
        'replaces_plan_id':first['plan_id'],'change_reason':'Current sources support a revised horizon'},
        {'event_brief':'','portfolio_summary':str(brief),'source_plan_refs':brief.plan_refs})
    assert plan_qualification(store,'SYNTHETIC',second)['allowed']
    append_jsonl(tmp_path/'integrity/exclusions.jsonl',{'artifact_id':'event:'+eid})
    assert not plan_qualification(store,'SYNTHETIC',second)['allowed']
    assert '876.54321' not in plan_brief(store,'SYNTHETIC')


@pytest.mark.parametrize('revoked',['model:historical_path_generator','dataset:synthetic-history','evaluation:synthetic-temporal-test','protocol:synthetic-preregistered'])
def test_plan_rechecks_forecast_generator_and_all_evaluation_parents(tmp_path,monkeypatch,revoked):
    from tests.integrity_helpers import approve_historical_generator
    from openinvest.core.memory_store import append_jsonl
    from openinvest.services.historical_evidence import qualification
    from openinvest.services.review_plans import plan_qualification
    monkeypatch.setattr('openinvest.core.decision_evidence.code_version',lambda:'synthetic-version')
    store=MemoryStore(tmp_path/'memory');approve_historical_generator(tmp_path)
    proof=qualification(tmp_path);assert proof['forecast_use_allowed']
    saved=_bound_family_plan(store,plan(),{'historical_qualification':proof,'event_brief':''})
    assert plan_qualification(store,'SYNTHETIC',saved)['allowed']
    append_jsonl(tmp_path/'integrity/exclusions.jsonl',{'artifact_id':revoked})
    assert not plan_qualification(store,'SYNTHETIC',saved)['allowed']


def test_shared_plan_ancestors_are_memoized_and_budget_failure_is_not_cached(tmp_path,monkeypatch):
    from openinvest.services.review_plans import plan_qualification
    from openinvest.core import decision_evidence
    monkeypatch.setattr(decision_evidence,'code_version',lambda:'synthetic-version')
    store=MemoryStore(tmp_path/'memory');leaf=None
    for generation in range(8):
        brief=plan_brief(store,'SYNTHETIC')
        inputs={'event_brief':'','portfolio_summary':str(brief),'source_plan_refs':getattr(brief,'plan_refs',[])}
        for purpose in ('review','risk'):
            # Each write changes the current plan. Capture the actual current
            # references for the next request instead of reusing a stale brief.
            brief=plan_brief(store,'SYNTHETIC')
            inputs={'event_brief':'','portfolio_summary':str(brief),'source_plan_refs':getattr(brief,'plan_refs',[])}
            previous=store.state_get('review_plan_'+('risk_' if purpose=='risk' else '')+'SYNTHETIC')
            spec={**plan(),'expires_at':(NOW+timedelta(days=7,hours=generation)).isoformat()}
            if previous:spec.update(replaces_plan_id=previous['plan_id'],change_reason='Independent refreshed sources')
            saved=_bound_family_plan(store,spec,inputs,purpose=purpose)
            if leaf is None:leaf=saved
    calls=[]
    monkeypatch.setattr(decision_evidence,'code_version',lambda:calls.append(1) or 'synthetic-version')
    assert plan_qualification(store,'SYNTHETIC',saved,purpose='risk')['allowed'] and len(calls)==1
    audit={'memo':{},'nodes':128,'code_version':None}
    assert not plan_qualification(store,'SYNTHETIC',saved,purpose='risk',_audit=audit)['allowed']
    audit['nodes']=0
    assert plan_qualification(store,'SYNTHETIC',leaf,_audit=audit)['allowed']
