"""Directional advice uses a different authorization from sizing an order."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from openinvest.core import decision_evidence as evidence
from openinvest.core.committee.reasoning_quality import POLICY
from openinvest.core.evidence_eligibility import digest
from openinvest.core.holder_direction import direction_projection, display_text, public_verdict
from openinvest.services.position_facts import SCHEMA


def proposal(context_id):
    refs = [('fall','Observed gold price weakened.'),('bounce','Last rally recovered within a week.')]
    return {'verdict':'TRIM','decision_status':'READY','alloc_cny':-1500,'exit_intent':'risk_reduction',
            '_raw_proposal':{'verdict':'TRIM','alloc_cny':-1500},'raw':'confidential raw memo',
            'holder_direction':{'basis':'market_only_for_holder','support_citation':'fall','counter_citation':'bounce'},
            'reasoning_review':{'policy':POLICY,'origin':'backend_api','status':'passed','checks':{
                'source_attribution':'passed','constraint_authority':'passed','internal_consistency':'passed'}},
            'scenario_validation':{'status':'not_requested','errors':[],'market_citation_validation':{
                'context_ref':context_id,'status':'bound','errors':[],
                'citations':[{'citation_id':k,'context_ref':context_id,'source_quote':q} for k,q in refs]}}}


def health(context_id, units=4):
    account_digest='a'*64
    facts={'schema':SCHEMA,'symbol':'GOLD','quantity':{'status':'qualified','value':units,
           'source_ref':f'ledger:{account_digest}:holdings:GOLD:current_quantity'},'quote':{'status':'unknown'}}
    return {'target_symbol':'GOLD','context_id':context_id,'ledger_evidence':{'content_sha256':account_digest},
            'has_df':True,'market_reference':{'scope':'market_snapshot_not_position_quote','asof':evidence.utc_now().isoformat(),
            'source_ref':'market_reference:'+digest('test market'),'freshness':'observed_quote','status':'qualified'},
            'position_facts':{**facts,'position_ref':digest(facts)}}


def test_no_native_quote_allows_reasons_but_cannot_grant_an_amount():
    v = proposal('b' * 32)
    h = health('b' * 32)
    for _ in range(2):
        evidence.enforce_input_health(v,h)
        assert not evidence.advice_qualified(v) and v['alloc_cny']==0
        assert direction_projection(v,personal_only=True)['direction']=='TRIM'
        assert 'confidential raw memo' not in str(public_verdict(v))
        assert '1500' not in display_text(v)
    assert not public_verdict(v,current=False)['holder_direction_display']


@pytest.mark.parametrize(("raw", "direction", "policy", "allowed"), [
    ("BUY", "ACCUMULATE", {"_defense_dca": "tranche", "_defense_dca_tranche_idx": 1}, True),
    ("BUY", "ACCUMULATE", {"_defense_downgrade": "buy_to_accumulate", "decision_status": "CONSTRAINED",
                            "constraint_reason": "defense_buy_to_accumulate"}, True),
    ("BUY", "ACCUMULATE", {}, False),
    ("BUY", "ACCUMULATE", {"_defense_dca": "tranche", "_defense_dca_tranche_idx": 0}, False),
    ("BUY", "ACCUMULATE", {"_defense_dca": "blocked_spacing", "_defense_dca_tranche_idx": 1}, False),
    ("TRIM", "ACCUMULATE", {"_defense_dca": "tranche", "_defense_dca_tranche_idx": 1}, False),
    ("ACCUMULATE", "BUY", {"_defense_dca": "tranche", "_defense_dca_tranche_idx": 1}, False),
])
def test_only_a_backend_buy_restriction_retains_confirmed_gold_add_direction(raw, direction, policy, allowed):
    context_id = "b" * 32
    v, h = proposal(context_id), health(context_id)
    h["target_symbol"] = "GC=F"
    position = h["position_facts"]
    position["symbol"] = "GC=F"
    fingerprint = h["ledger_evidence"]["content_sha256"]
    position["quantity"].update(unit="g", source_ref=f"ledger:{fingerprint}:holdings:GC=F:current_quantity")
    position["position_ref"] = digest({key: value for key, value in position.items() if key != "position_ref"})
    h["market_reference"].update(currency="USD", unit="oz")
    v.update(verdict=direction, _original_verdict=raw, alloc_cny=1000, **policy)
    v["_raw_proposal"]["verdict"] = raw
    for _ in range(2):
        evidence.enforce_input_health(v, h)
        public = public_verdict(v)
        assert public["verdict"] == (direction if allowed else "UNCLEAR")
        assert public["alloc_cny"] == 0 and public["trade_authorized"] is False
        assert bool(direction_projection(v)) is allowed


def _assert_context_rejection(final, reason, original):
    assert final["verdict"] == "UNCLEAR" and final["decision_status"] == "DATA_UNTRUSTED"
    assert final["alloc_cny"] == 0 and final["confidence"] == 0
    assert final["qualification_reason"] == final["hold_reason"] == reason
    for key in ("holder_direction", "holder_direction_display", "before_account_gate",
                "account_execution_unverified", "bank_reassessment_basis"):
        assert key not in final
    assert final["reasoning_review"] == original["reasoning_review"]
    assert final["_raw_proposal"] == original["_raw_proposal"]


def test_persist_rejects_previously_qualified_direction_when_context_is_missing(tmp_path, monkeypatch):
    from openinvest.core.committee import persist
    from openinvest.core.committee.debate import CommitteeReport
    from openinvest.core.memory_store import MemoryStore

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr(persist, "MemoryStore", lambda: store)
    monkeypatch.setattr(persist, "_capture_macro_context", lambda **_: {})
    context = evidence.prepare_context(store.root, "GOLD", {})
    context_id = context["context_id"]
    v, h = proposal(context_id), health(context_id)
    v.update(confidence=.68, dominant_view="risk")
    v["_raw_proposal"]["holder_direction"] = dict(v["holder_direction"])
    original = json.loads(json.dumps(v))
    evidence.enforce_input_health(v, h)
    assert direction_projection(v)["direction"] == "TRIM"
    (store.root / ".evidence/contexts" / (context_id + ".json")).unlink()
    report = CommitteeReport(asset={"symbol": "GOLD"}, cio_memo=v["raw"], cio_raw_response=v["raw"],
                             risk_view="SIGNAL: ok\nMARKET_RISK: ordinary\nLIQUIDITY: available")

    persist._persist(report, v, input_health=h)
    _assert_context_rejection(v, "context_changed", original)
    artifact = store.root / ".evidence/decisions" / (v["decision_id"] + ".json")
    payload = json.loads(artifact.read_bytes())["payload"]
    _assert_context_rejection(payload["validated_proposal"], "context_changed", original)
    assert payload["raw_proposal"]["cio_raw_response"] == original["raw"]
    assert payload["raw_proposal"]["original_model_memo"] == original["raw"]
    assert payload["raw_proposal"]["fields"] == original["_raw_proposal"]
    assert "DATA_UNTRUSTED" in report.cio_memo and original["raw"] not in report.cio_memo
    assert not evidence.current_decision(store.root, v, "GOLD", purpose="display")


@pytest.mark.parametrize(("deadline", "reason"), [
    (-1, "bound_bank_review_expired"),
    (None, "context_changed"),
])
def test_record_rejects_late_review_state_with_same_safe_reason(tmp_path, deadline, reason):
    from openinvest.services.review_plans import _BANK_GOLD_SYMBOL

    original = proposal("b" * 32)
    v, h = json.loads(json.dumps(original)), health("b" * 32)
    evidence.enforce_input_health(v, h)
    assert direction_projection(v)
    v["bank_reassessment_basis"] = "holder"
    expiry = evidence.utc_now().timestamp() + deadline if deadline is not None else None
    context = {"inputs": {"trigger_requests": [{"valid_until": expiry, "symbol": _BANK_GOLD_SYMBOL}]}}
    raw = {"cio_raw_response": original["raw"], "fields": original["_raw_proposal"]}
    result = evidence.record_decision(tmp_path / "memory", _BANK_GOLD_SYMBOL, raw, v, h,
                                      prepared_context=context, defer_generation=True)
    _assert_context_rejection(v, reason, original)
    assert h["decision_status"] == "DATA_UNTRUSTED" and h["context_error"]
    archive = tmp_path / "memory/.evidence/decisions" / (result["decision_id"] + ".json")
    payload = json.loads(archive.read_bytes())["payload"]
    assert payload["raw_proposal"] == raw
    _assert_context_rejection(payload["validated_proposal"], reason, original)


@pytest.mark.parametrize("reason", ["context_changed", "bound_bank_review_expired"])
def test_legacy_source_rejection_displays_safely_without_rewriting_history(tmp_path, reason):
    from openinvest.connectors.web_api.routers.committee import _result_for_display
    from openinvest.core.holder_direction import ENTRY_QUOTE_CONDITION

    legacy, h = proposal("b" * 32), health("b" * 32)
    evidence.enforce_input_health(legacy, h)
    legacy.update(verdict="UNCLEAR", alloc_cny=0, decision_status="DATA_UNTRUSTED", hold_reason=reason)
    legacy["_raw_proposal"]["holder_direction"] = {"entry_quote_condition": ENTRY_QUOTE_CONDITION}
    artifact = tmp_path / "old.json"
    artifact.write_text(json.dumps(legacy))
    before = artifact.read_bytes()
    for current in (True, False):
        public = public_verdict(legacy, current=current)
        assert public["verdict"] == "UNCLEAR" and public["decision_status"] == "DATA_UNTRUSTED"
        assert public["qualification_reason"] == reason and public["holder_direction_display"] is None
        assert not public["trade_authorized"] and not public["current_advice_valid"]
    legacy["_raw_proposal"].pop("holder_direction")
    row = _result_for_display("GOLD", {"verdict": legacy, "cio_memo": "Legacy unsafe direction text"})
    assert row["verdict"]["qualification_reason"] == reason and not row["cio_memo"]
    assert artifact.read_bytes() == before


@pytest.mark.parametrize("wire_format", ["json", "text"])
def test_trim_cannot_silently_drop_an_addition_only_quote_condition(wire_format):
    from openinvest.core.committee.cio_parse import parse_cio_memo, strict_cio_json
    from openinvest.core.committee.scenarios import narrative_schema_errors
    from openinvest.core.holder_direction import ENTRY_QUOTE_CONDITION

    context_id = "b" * 32
    original = proposal(context_id)
    holder = {**original["holder_direction"], "entry_quote_condition": ENTRY_QUOTE_CONDITION}
    fields = {"verdict": "TRIM", "confidence": .6, "dominant_view": "quant", "suggested_alloc_cny": -1500,
              "exit_intent": "risk_reduction", "holder_direction": holder, "memo": "Synthetic conditional trim"}
    if wire_format == "json":
        parsed = parse_cio_memo(fields["memo"], fields=strict_cio_json(json.dumps(fields)))
    else:
        wire = ("VERDICT: TRIM\nCONFIDENCE: 0.6\nDOMINANT_VIEW: quant\nSUGGESTED_ALLOC_CNY: -1500\n"
                "EXIT_INTENT: risk_reduction\n" + f"HOLDER_DIRECTION_JSON: {json.dumps(holder)}\n\n{fields['memo']}")
        parsed = parse_cio_memo(wire)
    raw = parsed["_raw_proposal"]
    assert raw["verdict"] == "TRIM" and raw["holder_direction"] == holder
    assert {"code": "proposal_schema_invalid", "path": "holder_direction.entry_quote_condition"} in narrative_schema_errors(raw)
    # Even an old review that returned passed cannot promote the incompatible direction.
    parsed.update(reasoning_review=original["reasoning_review"], scenario_validation=original["scenario_validation"])
    evidence.enforce_input_health(parsed, health(context_id))
    assert direction_projection(parsed) is None and not evidence.advice_qualified(parsed)
    display = public_verdict(parsed)
    assert display["verdict"] == "UNCLEAR" and display["alloc_cny"] == 0 and not display["trade_authorized"]
    assert display["qualification_reason"] == "entry_quote_condition_invalid_for_direction"
    assert parsed["_raw_proposal"] == raw and raw["holder_direction"] == holder


@pytest.mark.parametrize("legacy_status", ["READY", "REVIEW_REQUIRED"])
def test_legacy_trim_quote_condition_cannot_be_displayed_or_reused(tmp_path, legacy_status):
    from openinvest.core.holder_direction import ENTRY_QUOTE_CONDITION, current_public_verdict

    root = tmp_path / "memory"
    context = evidence.prepare_context(root, "GOLD", {})
    context_id = context["context_id"]
    verdict = proposal(context_id)
    # Re-create the representation stored before the read guard, which lost the
    # qualifier on the projection while retaining it in the original proposal.
    evidence.enforce_input_health(verdict, health(context_id))
    assert direction_projection(verdict)["direction"] == "TRIM"
    verdict["decision_status"] = legacy_status
    verdict["_raw_proposal"]["holder_direction"] = {
        **verdict["holder_direction"], "entry_quote_condition": ENTRY_QUOTE_CONDITION,
    }
    ident = evidence.record_decision(root, "GOLD", {"cio_memo": "Synthetic original condition"}, verdict, {},
                                     context_id=context_id, defer_generation=True)
    evidence.seal_decision_transcript(root, ident, "Synthetic sealed original", publish=True)
    artifact = root / ".evidence/decisions" / (ident["decision_id"] + ".json")
    before = artifact.read_bytes()
    assert not evidence.current_decision(root, ident, "GOLD", purpose="display")
    public = current_public_verdict(root, "GOLD", {**verdict, **ident})
    assert public["verdict"] == "UNCLEAR" and public["holder_direction_display"] is None
    assert public["qualification_reason"] == "entry_quote_condition_invalid_for_direction"
    assert artifact.read_bytes() == before


@pytest.mark.parametrize('reason',['zero','invalid_source','quantity_mismatch','account_based','failed_review','wrong_context','same_quote','protocol_error'])
def test_secondary_failure_does_not_turn_into_personal_advice(reason):
    v = proposal('b' * 32)
    h = health('b' * 32, 0 if reason == 'zero' else 4)
    if reason == 'invalid_source':
        v['scenario_validation']['market_citation_validation']['errors'] = ['bad']
    if reason == 'quantity_mismatch':
        h['ledger_evidence']['content_sha256'] = 'c' * 64
    if reason == 'account_based':
        v['holder_direction']['basis'] = 'account_specific'
    if reason == 'failed_review':
        v['reasoning_review']['status'] = 'failed'
    if reason == 'wrong_context':
        h['context_id'] = 'c' * 32
    if reason == 'same_quote':
        v['holder_direction']['counter_citation'] = 'fall'
    if reason == 'protocol_error':
        h['model_output_errors'] = ['bad']
    evidence.enforce_input_health(v,h)
    assert not direction_projection(v)
    assert not evidence.advice_qualified(v)


def test_hypothetical_holder_requires_an_explicit_scenario():
    v = proposal('b' * 32)
    h = {
        'context_id': 'b' * 32,
        'has_df': True,
        'ledger_evidence': {'status': 'unavailable'},
        'hypothetical_holder': True,
    }
    evidence.enforce_input_health(v,h)
    assert direction_projection(v)['scope']=='hypothetical_holder'
    assert not direction_projection(v,personal_only=True)


@pytest.mark.parametrize('case', ['qualified', 'bid_only_below', 'equal_ask', 'revoked_posting',
                                  'stale_posting', 'paper_basis', 'wrong_instrument', 'arithmetic_warning'])
def test_conditional_bank_cost_direction_uses_the_buy_side_and_keeps_order_size_unknown(tmp_path, case):
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.runner.loaders import load_committee_history, load_market_reference
    from openinvest.services.position_facts import build_position_facts
    from tests.test_native_bank_decision_input import SYMBOL, _forbidden_fetch, _tape, _write_current_quote, _write_tape

    context_id = 'b' * 32
    now = datetime(2026, 11, 30, 9, 30, tzinfo=timezone.utc)
    store = MemoryStore(tmp_path / 'memory')
    _write_tape(store, _tape(now))
    posting, quote_id = _write_current_quote(store, now)  # 735.25 bid, 741.75 ask.
    if case == 'revoked_posting':
        Eligibility(store.data_root).revoke(quote_id, 'synthetic revocation')
    cutoff = now + timedelta(minutes=26) if case == 'stale_posting' else now
    frame = load_committee_history(SYMBOL, '2y', store, fetch=_forbidden_fetch, as_of=cutoff)
    book = {'bid_only_below': 738, 'equal_ask': posting['ask']}.get(case, 750)
    balance = 'paper_simulated' if case == 'paper_basis' else 'client_recorded'
    holding = {'symbol': SYMBOL, 'native_instrument': 'GC=F' if case == 'wrong_instrument' else SYMBOL,
               'kind': 'metal', 'proxy_kind': 'direct', 'unit_label': '克', 'cost_currency': 'CNY',
               'units': 40, 'avg_cost': book}
    account = {'status': 'client_recorded', 'ledger_domain': 'client_reported', 'content_sha256': 'a' * 64,
               'holdings': {SYMBOL: {'current_quantity': balance, 'cost_basis': balance,
                                     'valuation_unit_mapping': {'qualified': True}}}}
    facts = build_position_facts(SYMBOL, holding=holding, ledger_evidence=account, frame=frame, current_price=700)
    market = load_market_reference(SYMBOL, frame, 700)
    inputs = {'target_symbol': SYMBOL, 'position_facts': facts, 'ledger_evidence': account,
              'market_reference': market, 'context_id': context_id, 'prepared_at': cutoff.isoformat(), 'has_df': True}
    verdict = proposal(context_id)
    verdict.update(verdict='ACCUMULATE', alloc_cny=1500, exit_intent=None,
                   _raw_proposal={'verdict': 'ACCUMULATE', 'alloc_cny': 1500})
    verdict['holder_direction']['basis'] = 'bank_entry_cost'
    verdict['reasoning_review']['checks'].update(
        arithmetic='warning' if case == 'arithmetic_warning' else 'passed', time_and_units='passed',
    )
    for _ in range(2):  # Both initial processing and persistence enforce the size boundary.
        evidence.enforce_input_health(verdict, inputs)
        projection = direction_projection(verdict, personal_only=True)
        assert facts['quote']['status'] == 'unknown'
        assert verdict['alloc_cny'] == 0 and not evidence.advice_qualified(verdict)
        if case == 'qualified':
            assert projection['entry_cost_condition'] == 'all_in_entry_cost_below_book_cost'
            assert not projection['trade_authorized']
            assert '750' not in display_text(verdict) and '1500' not in display_text(verdict)
        else:
            assert projection is None
    if case in ('bid_only_below', 'equal_ask'):
        assert facts['bank_entry_cost']['pre_fee_relation'] == 'at_or_above'


def test_newer_input_beats_late_completion_and_cannot_authorize_another_context(tmp_path):
    root=tmp_path/'memory'
    a=evidence.prepare_context(root,'GOLD',{'market_data':'older price'})
    b=evidence.prepare_context(root,'GOLD',{'market_data':'newer price'})
    def complete(ctx):
        cid = ctx['context_id']
        v = proposal(cid)
        h = health(cid)
        evidence.enforce_input_health(v,h)
        ref=evidence.record_decision(root,'GOLD',{},v,h,context_id=cid)
        path=root/'.evidence/transcripts'/(ref['decision_id']+'.json')
        evidence._write_once(path,{'text':'checked'})
        path.with_suffix('.md').write_text('checked')
        return ref
    newest = complete(b)
    older = complete(a)
    assert evidence.current_decision(root,newest,'GOLD',purpose='display')
    assert not evidence.current_decision(root,newest,'GOLD')
    assert not evidence.current_decision(root,older,'GOLD',purpose='display')
    assert not evidence.current_decision(root,newest,'GOLD',purpose='completion',expected_context=a['context_id'])
    assert not evidence.current_decision(tmp_path/'other_account/memory',newest,'GOLD',purpose='display')
    assert evidence.latest_display_decision(root,'GOLD')['decision_id']==newest['decision_id']


from tests.test_reviewed_signal_hold import bound


def test_personal_notice_uses_the_same_projection_at_both_channel_attempts(bound,monkeypatch):
    from openinvest.jobs.notification_delivery import current_holder_notice,reconcile_decisions
    from openinvest.services.notification_outbox import validated_delivery_payload
    b=bound
    path=b.store.root/'.evidence/decisions'/(b.did+'.json')
    record = json.loads(path.read_text())
    p = record['payload']
    v = proposal(b.cid)
    h = health(b.cid)
    evidence.enforce_input_health(v,h)
    p['validated_proposal'] = v
    p['input_health'] = h
    record['sha256'] = digest(p)
    path.write_text(json.dumps(record))
    assert current_holder_notice(b.store,b.did,b.symbol,now=b.now) is None  # Default shadow.
    monkeypatch.setattr('openinvest.services.holder_direction_release.approved_release',lambda *args:'a'*64)
    notice=current_holder_notice(b.store,b.did,b.symbol,now=b.now)
    assert notice['direction_only'] and 'confidential raw memo' not in notice['plain']
    assert not current_holder_notice(b.store,b.did,b.symbol,now=b.now,expected_trigger={'another':'version'})
    reconcile_decisions(b.store,b.box,now=b.now)
    with b.box.connection() as db:
        row=db.execute("SELECT payload FROM notifications WHERE category='committee_result'").fetchone()
    queued=json.loads(row[0])
    assert validated_delivery_payload(b.store,queued)==queued
    assert validated_delivery_payload(b.store,{**queued,'plain':'SELL 500g now'})['decision_quality']
    b.state.current=False
    revoked=validated_delivery_payload(b.store,queued)
    assert revoked['decision_quality'] and 'TRIM' not in revoked['plain']


def test_quality_marker_never_authorizes_arbitrary_stored_amounts():
    from openinvest.services.notification_outbox import validated_delivery_payload
    old={'decision_id':'b'*32,'plain':'sell 100 g','html':'private','discord':'buy 100 g','decision_quality':True}
    clean=validated_delivery_payload(None,old)
    assert clean['decision_quality'] and clean['decision_id']==old['decision_id']
    assert '100 g' not in str(clean) and validated_delivery_payload(None,clean)==clean


def test_paper_balance_keeps_hypothetical_scope_even_with_qualified_quantity():
    v = proposal('b' * 32)
    h = health('b' * 32)
    h['hypothetical_holder'] = True
    evidence.enforce_input_health(v,h)
    assert direction_projection(v)['scope']=='hypothetical_holder' and not direction_projection(v,personal_only=True)


def test_stale_intraday_market_cannot_authorize_direction_even_with_good_execution_review():
    from datetime import timedelta
    v = proposal('b' * 32)
    h = health('b' * 32)
    h['market_reference']['asof']=(evidence.utc_now()-timedelta(hours=1)).isoformat()
    evidence.enforce_input_health(v,h)
    assert not direction_projection(v) and not evidence.advice_qualified(v)


def test_synthetic_budget_and_quote_do_not_authorize_a_real_order():
    v = proposal('b' * 32)
    h = health('b' * 32)
    h['hypothetical_holder'] = True
    q=h['position_facts']
    q['quote']={'status':'qualified','price':150.0}
    q['position_ref']=digest({k:value for k,value in q.items() if k!='position_ref'})
    evidence.enforce_input_health(v,h)
    assert v['alloc_cny']==0
    assert direction_projection(v)['scope']=='hypothetical_holder' and not evidence.advice_qualified(v)



def test_second_health_pass_cannot_reuse_projection_after_holder_evidence_changes():
    v = proposal('b' * 32)
    h = health('b' * 32)
    evidence.enforce_input_health(v,h)
    assert direction_projection(v,personal_only=True)
    h['ledger_evidence']['content_sha256']='e'*64
    evidence.enforce_input_health(v,h)
    assert not direction_projection(v)


@pytest.mark.parametrize('failed_artifact',['decision','transcript_md','transcript_json'])
def test_incomplete_seal_never_replaces_previous_display(tmp_path,monkeypatch,failed_artifact):
    root=tmp_path/'memory'
    symbol='GOLD'
    def decision(ctx, *, deferred=True):
        v = proposal(ctx['context_id'])
        h = health(ctx['context_id'])
        evidence.enforce_input_health(v,h)
        return evidence.record_decision(root,symbol,{},v,h,context_id=ctx['context_id'],defer_generation=deferred)
    first=decision(evidence.prepare_context(root,symbol,{'market_data':'earlier'}))
    evidence.seal_decision_transcript(root,first,'first immutable transcript',publish=True)
    assert evidence.current_decision(root,first,symbol,purpose='display')
    later=evidence.prepare_context(root,symbol,{'market_data':'newer'})
    path = evidence._sequence_path(root,symbol)
    prior_head=evidence._read_order(path)['head']
    write=evidence._write_once
    def interrupted(path, payload):
        if (failed_artifact=='decision' and path.parent.name=='decisions') or (failed_artifact=='transcript_json' and path.parent.name=='transcripts'):
            raise OSError('injected unavailable storage')
        return write(path,payload)
    monkeypatch.setattr(evidence,'_write_once',interrupted)
    with pytest.raises(OSError):
        incomplete=decision(later, deferred=failed_artifact!='decision')
        if failed_artifact=='transcript_md':
            (root/'.evidence/transcripts'/(incomplete['decision_id']+'.md')).mkdir()
        evidence.seal_decision_transcript(root,incomplete,'second immutable transcript',publish=True)
    assert evidence._read_order(path)['head']==prior_head
    assert evidence.current_decision(root,first,symbol,purpose='display')
    if failed_artifact!='decision':
        assert not evidence.current_decision(root,incomplete,symbol,purpose='display')



def test_delayed_replacement_once_even_after_renderer_clock_advances(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from openinvest.core.memory_store import MemoryStore
    from openinvest.services import notifier
    from openinvest.services.notification_outbox import NotificationOutbox
    now=datetime.now(timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            cls.next_tick+=timedelta(seconds=1)
            return cls.next_tick if tz else cls.next_tick.replace(tzinfo=None)
    Clock.next_tick=now
    monkeypatch.setattr(notifier,'datetime',Clock)
    outbox=NotificationOutbox(MemoryStore(tmp_path/'memory'))
    stale=outbox.enqueue('old',{'symbol':'GOLD','decision_id':'d'*32,'subject':'decision','plain':'BUY NOW','html':'BUY NOW','discord':'BUY NOW'},
                         category='committee_result',policy='decision',now=now)
    seen=[]
    for i in range(4):
        outbox.flush(now=now+timedelta(hours=i),sender=lambda channel,p:seen.append((channel,p)) or True)
    assert sorted(channel for channel,_ in seen)==['discord','email']
    assert all(p['supersedes_notification']==stale and 'BUY NOW' not in str(p) for _,p in seen)
    assert len({p['notification_id'] for _,p in seen})==1
