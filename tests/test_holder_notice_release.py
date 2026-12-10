"""An operator activation cannot turn a backtest or a model's status field into permission."""
import json
from pathlib import Path

import pytest

from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.learning_control import ResearchJournal
from openinvest.core.memory_store import MemoryStore
from openinvest.services.holder_direction_release import approved_release, identity, _enabled_file
from openinvest.services.notification_outbox import NotificationOutbox
from tests.test_evaluation_protocol import protocol as legacy_protocol
from tests.test_evidence_eligibility import approve


@pytest.fixture
def dossier(tmp_path, request):
    # Synthetic independent administrative grants exist only in this process's isolated filesystem.
    root=tmp_path
    NotificationOutbox(MemoryStore(root/'memory'))
    release={**identity(root,'QA','protection'),'author':'candidate-author'}
    p={'schema':'openinvest.shadow_score.v1','designation':'prospective','candidate_id':'qarelease','instrument':'QA',
       'model_version':release['model_version'],'version_sha256':{'code':release['code_sha256']},'action_policy':{'objective':'protection'},
       'frozen_at':'2025-01-28T00:00:00+00:00','blocks':[['2025-02-01T00:00:00+00:00','2025-04-30T00:00:00+00:00']]}
    price_set = {'unit': 'synthetic-test-only', 'rows': 7}
    ds = digest(price_set)
    legacy = legacy_protocol()
    legacy['designation'] = 'prospective_investment_evaluation'
    reg=ResearchJournal(root)
    reg.register({'id':'qarelease','shadow_protocol_sha256':digest(p)}, legacy)
    audit_path = root / 'integrity/candidates/qarelease.json'
    record = json.loads(audit_path.read_text())
    record['registered_at'] = '2025-01-27T00:00:00+00:00'
    audit_path.write_text(json.dumps(record))
    (root/'integrity/final_set_uses.json').write_text(json.dumps({'datasets':{ds:'qarelease'},'windows':[
        {'candidate':'qarelease','start':legacy['final_start'],'end':legacy['final_end']}]}))
    version = getattr(request, 'param', 'v2')
    score={'schema':f'openinvest.shadow_score_result.{version}','protocol_sha256':digest(p),'designation':'prospective',
           'prediction':{'status':'passed'},'action':{'status':'passed'},'publication_authorized':False,
           'execution_authorized':False,'learning_authorized':False}
    release.update(final_dataset_sha256=ds,protocol_sha256=digest(p),score_sha256=digest(score))
    reviews=[dict(role=role,reviewer=person,release_sha256=digest(release),conclusion='passed',open_blockers=[])
             for role,person in [('engineering','one'),('data','two'),('statistics','three')]]
    parents={'protocol:'+digest(p):p,'evaluation:'+digest(score):score,'dataset:'+ds:price_set}
    parents.update({'review:'+digest(r):r for r in reviews})
    for name, value in parents.items():
        approve(root, name, value)
    approve(root,'release:holder_notices:'+digest(release),release,parents=list(parents))
    bundle={'release':release,'protocol':p,'score':score,'reviews':reviews}
    f=_enabled_file(root,'QA','protection')
    return root,f,bundle


def test_requires_administrative_activation_and_each_current_authority(dossier):
    root, path, b = dossier
    model = b['protocol']['model_version']
    assert approved_release(root,'QA','TRIM',model) is None
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(b))
    assert approved_release(root,'QA','TRIM',model)==digest(b['release'])
    assert approved_release(root,'QA','BUY',model) is None
    assert approved_release(root,'other','TRIM',model) is None
    assert approved_release(root,'QA','TRIM','different-provider-model') is None
    Eligibility(root).revoke('evaluation:'+digest(b['score']),'synthetic revoked test')
    assert approved_release(root,'QA','TRIM',model) is None


@pytest.mark.parametrize('dossier', ['v1'], indirect=True)
def test_pre_scope_pass_remains_readable_but_cannot_release(dossier):
    root, path, bundle = dossier
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(bundle))

    assert approved_release(root,'QA','TRIM',bundle['protocol']['model_version']) is None
    assert json.loads(path.read_text()) == bundle


@pytest.mark.parametrize('change',['shadow_score','insufficient','author_reviews_self','wrong_scope','changed_code','unregistered_report','partial_authority','no_reservation'])
def test_invalid_bundle_stays_shadow(dossier,change):
    root, path, b = dossier
    model = b['protocol']['model_version']
    if change == 'shadow_score':
        b['score']['designation'] = 'retrospective'
    if change == 'insufficient':
        b['score']['action']['status'] = 'insufficient_evidence'
    if change == 'author_reviews_self':
        b['reviews'][0]['reviewer'] = b['release']['author']
    if change == 'wrong_scope':
        b['release']['notification_scope'] = 'c' * 32
    if change == 'changed_code':
        b['release']['code_sha256'] = 'c' * 64
    if change == 'unregistered_report':
        b['score']['alternate'] = 'unreviewed candidate'
    if change == 'partial_authority':
        (root / 'integrity/eligibility.json').unlink()
    if change == 'no_reservation':
        (root / 'integrity/final_set_uses.json').unlink()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(b))
    assert approved_release(root,'QA','TRIM',model) is None



def test_disabled_gate_stops_queued_direction_without_sending_a_replacement(tmp_path):
    from datetime import datetime, timezone
    box = NotificationOutbox(MemoryStore(tmp_path / 'memory'))
    now = datetime.now(timezone.utc)
    ident=box.enqueue('only-direction',{'direction_only':True,'symbol':'QA','decision_direction':'TRIM',
                     'holder_release':'a'*64,'holder_release_model':'test','plain':'direction','discord':'direction'},
                      category='committee_result',policy='decision',now=now)
    called=[]
    for _ in range(2):
        box.flush(now=now,sender=lambda *args:called.append(args) or True)
    assert called==[]
    assert {c['status'] for c in box.receipt(ident)['channels'].values()}=={'suppressed'}
