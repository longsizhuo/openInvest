"""Market observations, analysis eligibility and transport have distinct lifetimes."""
from datetime import timedelta
import json

from openinvest.jobs import price_sentinel as sentinel
from openinvest.services.analysis_dispatch import current_targets, dispatch_followups
from openinvest.services.notification_outbox import NotificationOutbox
from openinvest.services.review_plans import queue_plan_reviews, update_plan
from tests.test_price_sentinel import pipeline
from tests.test_price_observation_components import context
from tests.test_sentinel_opportunity_review import REAL_QUEUE, holding, observed_day, ownership


def test_untracked_verified_holding_uses_only_its_own_authorized_account(context, monkeypatch):
    store = context.store
    row = holding()
    ownership(context,monkeypatch,row)
    store.write('strategy','strategy',{'target_assets':[{'symbol':'OTHER'}]},'')
    assert current_targets(store) == {'OTHER'}
    store.write('strategy','strategy',{'target_assets':[{'symbol':'OTHER'}],'analyze_held_positions':True},'')
    assert current_targets(store) == {'OTHER',row['symbol']}
    from openinvest.services.analysis_targets import committee_target
    from openinvest.core.portfolio_manager import PortfolioManager
    assert committee_target(PortfolioManager(store=store), row['symbol'])[0]['symbol'] == row['symbol']
    monkeypatch.setattr(sentinel,'_queue_event',REAL_QUEUE)
    observed_day(context,100)
    sentinel.run(dry_run=False)
    context.now += timedelta(days=1)
    observed_day(context,125)
    sentinel.run(dry_run=False)
    with NotificationOutbox(store).connection() as db:
        rows = db.execute('SELECT payload FROM notifications').fetchall()
        assert len(rows) == 1
        assert json.loads(rows[0][0])['followup']['symbols'] == ['SYNTHETIC']
    ownership(context,monkeypatch,dict(row,units=0))
    assert current_targets(store) == {'OTHER'}  # Exiting before analysis withdraws holding-only eligibility.


def test_authorized_analysis_can_start_before_delivery_attempt_and_cannot_repeat(pipeline):
    sentinel.run(dry_run=False)
    box = pipeline.box()
    with box.connection() as db:
        db.execute("UPDATE deliveries SET status='suppressed'")
        assert db.execute('SELECT sum(attempts) FROM deliveries').fetchone()[0] == 0
    dispatch_followups(box,now=pipeline.now)
    dispatch_followups(box,now=pipeline.now)
    assert pipeline.trigger.call_count == 1
    assert [entry[0] for entry in pipeline.calls] == ['analysis']


def test_analysis_window_expires_without_spending(pipeline):
    sentinel.run(dry_run=False)
    box = pipeline.box()
    with box.connection() as db:
        row=db.execute('SELECT payload FROM notifications').fetchone()
    expiry = json.loads(row[0])['followup']['valid_until']
    dispatch_followups(box,now=pipeline.now.fromtimestamp(expiry, pipeline.now.tzinfo))
    pipeline.trigger.assert_not_called()
    with box.connection() as db:
        assert tuple(db.execute('SELECT status,error FROM followups').fetchone()) == ('expired','analysis_window_expired')


def test_replaced_plan_is_rechecked_for_channels_and_dispatch(pipeline,monkeypatch):
    monkeypatch.setattr('openinvest.services.review_plans.plan_qualification',lambda *a,**k:{'allowed':True})
    store,now = pipeline.store,pipeline.now
    plan={'conditions':[{'metric':'quote_price','op':'<=','value':100,'unit':'USD/oz'}],
          'expires_at':(now+timedelta(days=1)).isoformat()}
    original=update_plan(store,'GC=F',plan,now=now)
    triggered=update_plan(store,'GC=F',observations={'quote_price':{'value':99,'unit':'USD/oz'}},now=now)
    old=queue_plan_reviews(store,'GC=F',[triggered],now=now)
    replacement={**plan,'conditions':[{'metric':'quote_price','op':'<=','value':90,'unit':'USD/oz'}],
                 'replaces_plan_id':original['plan_id'],'change_reason':'new facts'}
    update_plan(store,'GC=F',replacement,now=now)
    box = pipeline.box()
    box.flush(now=now,only_id=old,sender=pipeline.sender)
    dispatch_followups(box,now=now,only_id=old)
    assert pipeline.calls == []
    with box.connection() as db:
        assert {x['status'] for x in db.execute('SELECT status FROM deliveries')} == {'suppressed'}
        assert db.execute('SELECT status FROM followups').fetchone()['status'] == 'revoked'


def test_queued_plan_does_not_run_after_parent_loses_eligibility(pipeline,monkeypatch):
    from openinvest.services.agent_queue import pending_committee_items
    allowed = {'value':True}
    monkeypatch.setenv('INVEST_REASONING_BY','agent')
    monkeypatch.setattr('openinvest.services.review_plans.plan_qualification',lambda *a,**kw:{'allowed':allowed['value']})
    store, now = pipeline.store, pipeline.now
    update_plan(store,'GC=F',{'conditions':[{'metric':'quote_price','op':'<=','value':100,'unit':'USD/oz'}],
                             'expires_at':(now+timedelta(days=1)).isoformat()},now=now)
    record=update_plan(store,'GC=F',observations={'quote_price':{'value':99,'unit':'USD/oz'}},now=now)
    item=queue_plan_reviews(store,'GC=F',[record],now=now)
    box=pipeline.box()
    dispatch_followups(box,now=now,only_id=item)
    assert len(pending_committee_items(now=now,memory_root=store.root)) == 1
    allowed['value']=False
    assert pending_committee_items(now=now,memory_root=store.root) == []
    box.flush(now=now,sender=pipeline.sender)
    assert pipeline.calls == []


def test_previous_advice_is_only_a_signed_proposal_and_fills_stay_unknown(tmp_path,monkeypatch):
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core import decision_evidence as proof
    from openinvest.services.review_plans import plan_brief
    store=MemoryStore(tmp_path/'memory')
    prior=proof.prepare_context(store.root,'GC=F',{})
    verdict={'verdict':'HOLD','decision_status':'READY','reasoning_review':{'status':'passed'}}
    health=proof.record_decision(store.root,'GC=F',{},verdict,{},context_id=prior['context_id'])
    path=store.root/'.evidence/transcripts'/(health['decision_id']+'.json')
    proof._write_once(path,{'text':'synthetic'})
    path.with_suffix('.md').write_text('synthetic')
    brief=plan_brief(store,'GC=F')
    assert brief.prior_decision_ref['direction']=='HOLD' and brief.prior_decision_ref['execution']=='unknown'
    inputs={'portfolio_summary':str(brief),'prior_decision_ref':brief.prior_decision_ref}
    next_context=proof.prepare_context(store.root,'GC=F',inputs)
    assert proof.load_context(store.root,next_context['context_id'],'GC=F')['inputs']['prior_decision_ref']==brief.prior_decision_ref
    from openinvest.core.evidence_eligibility import Eligibility
    Eligibility(store.data_root).revoke('decision:'+health['decision_id'],'synthetic bad source')
    import pytest
    with pytest.raises(ValueError):
        proof.load_context(store.root,next_context['context_id'],'GC=F')
    assert not plan_brief(store,'GC=F').prior_decision_ref
