"""Concurrent governance changes defer pre-paid selection, never source checks or receipts."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from openinvest.core.evidence_eligibility import Eligibility, EvidenceIntegrityError
from openinvest.jobs import fixed_invest as jobs
from openinvest.services import source_reporting
from tests.test_fixed_invest_jobs import owner
from tests.test_news_source_snapshots import captured_sina


@pytest.mark.parametrize('change', ['audit', 'revoke'])
@pytest.mark.parametrize('at_check', [1, 2])
def test_concurrent_governance_change_requires_a_current_final_check(
        owner, monkeypatch, change, at_check):
    item = captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    report = source_reporting.reporting_use
    checked = []
    calls = []
    audit_id = 'event:unrelated-concurrent-audit'
    snapshot_id = 'source_snapshot:' + item['source_snapshot_id']

    def write():
        gate = Eligibility(owner)
        if change == 'audit':
            gate.record_audit_lineage(audit_id, {'synthetic': 'new observation'}, set())
        else:
            gate.revoke(snapshot_id, 'synthetic withdrawal during selection')

    def concurrent_report(root, source, **kwargs):
        answer = report(root, source, **kwargs)
        checked.append(source)
        if len(checked) == at_check:
            with ThreadPoolExecutor(max_workers=1) as writer:
                writer.submit(write).result(timeout=5)
        return answer

    monkeypatch.setattr(source_reporting, 'reporting_use', concurrent_report)
    monkeypatch.setattr('openinvest.services.event_ingest.ingest_events',
        lambda items, **kwargs: calls.append(items) or {'status': 'ok', 'ingested': 0})
    deferred = jobs.sentinel()
    if at_check == 1:
        if change == 'audit':
            assert len(calls) == 1 and calls[0][0]['source_snapshot_id'] == item['source_snapshot_id']
        else:
            assert not calls and not list((owner / 'memory/.state').glob('fixed_invest_source_*.json'))
            assert deferred['unqualified_sources_not_sent_to_models'] == 1
        return
    assert deferred['status'] == 'deferred'
    assert deferred['selection_complete'] is False and deferred['remaining_current_sources'] is None
    assert deferred['normalization_attempts_started'] == deferred['new_model_calls'] == 0
    assert not calls and not list((owner / 'memory/.state').glob('fixed_invest_source_*.json'))
    resumed = jobs.sentinel()
    if change == 'audit':
        assert len(calls) == 1 and calls[0][0]['source_snapshot_id'] == item['source_snapshot_id']
        assert resumed['unresolved_sources_not_regenerated'] == 1
        record = json.loads((owner / 'integrity/eligibility.json').read_text())['artifacts'][audit_id]
        assert record['allowed_uses'] == ['audit'] and record['source_validity'] == 'pending_review'
        jobs.sentinel()
        assert len(calls) == 1  # the later pending receipt does not authorize another paid attempt
    else:
        assert snapshot_id in Eligibility(owner).excluded_ids()
        assert not calls  # a fresh run cannot reuse the withdrawn selection


def test_governance_change_while_view_is_loaded_is_structured_and_unclaimed(owner, monkeypatch):
    captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    constructor = source_reporting.ReportingPolicy.__init__

    def changed_during_load(self, root):
        constructor(self, root)
        with ThreadPoolExecutor(max_workers=1) as writer:
            writer.submit(Eligibility(owner).record_audit_lineage,
                'event:concurrent-load', {'synthetic': 'audit'}, set()).result(timeout=5)

    monkeypatch.setattr(source_reporting.ReportingPolicy, '__init__', changed_during_load)
    monkeypatch.setattr('openinvest.services.event_ingest.ingest_events',
        lambda *args, **kwargs: pytest.fail('no normalization after a changed view'))
    result = jobs.sentinel()
    assert result['status'] == 'deferred' and result['normalization_attempts_started'] == 0
    assert not list((owner / 'memory/.state').glob('fixed_invest_source_*.json'))


def test_governance_error_after_possible_paid_start_retains_receipt_and_never_retries(owner, monkeypatch):
    item = captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    calls = []

    def interrupted(items, **kwargs):
        calls.append(items)
        raise EvidenceIntegrityError('synthetic withdrawal after a potentially paid operation')

    monkeypatch.setattr('openinvest.services.event_ingest.ingest_events', interrupted)
    with pytest.raises(EvidenceIntegrityError, match='potentially paid'):
        jobs.sentinel()
    receipt = owner / 'memory/.state' / ('fixed_invest_source_' + item['source_snapshot_id'] + '.json')
    assert json.loads(receipt.read_text())['phase'] == 'started'
    retry = jobs.sentinel()
    assert retry['status'] == 'degraded' and retry['unresolved_sources_not_regenerated'] == 1
    assert len(calls) == 1


def test_prepaid_deferral_is_json_and_nonzero_at_native_entry(owner, monkeypatch, capsys):
    captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    monkeypatch.setattr(source_reporting.GovernanceReads, 'require_current',
        lambda *args: (_ for _ in ()).throw(source_reporting.GovernanceViewChanged('synthetic stale view')))
    monkeypatch.setattr('sys.argv', ['fixed_invest', 'sentinel'])
    with pytest.raises(SystemExit) as stopped:
        jobs.main()
    value = json.loads(capsys.readouterr().out)
    assert stopped.value.code == 2 and value['status'] == 'deferred'
    assert value['new_model_calls'] == 0 and value['normalization_attempts_started'] == 0


def test_corrupt_snapshot_before_claim_is_not_a_governance_change(owner,monkeypatch):
    item=captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect',lambda **kwargs:{'status':'ok'})
    original=source_reporting.reporting_use
    calls=[]
    def corrupt_then_check(root,source,**kwargs):
        db=sqlite3.connect(owner/'db/source_snapshots.sqlite')
        old=db.execute('SELECT payload FROM raw_input_snapshots WHERE id=?',(item['source_snapshot_id'],)).fetchone()[0]
        payload = json.loads(old)
        payload['text'] = payload.get('text', '') + ' altered without updating digest'
        with db:
            db.execute(
                'UPDATE raw_input_snapshots SET payload=? WHERE id=?',
                (json.dumps(payload), item['source_snapshot_id']),
            )
        db.close()
        return original(root,source,**kwargs)
    monkeypatch.setattr(source_reporting,'reporting_use',corrupt_then_check)
    monkeypatch.setattr('openinvest.services.event_ingest.ingest_events',lambda *a,**kw:calls.append(a))
    result=jobs.sentinel()
    assert result['status']=='review_required'
    assert result['failure_reasons']==['source_integrity_failure_before_normalization']
    assert result['selection_complete'] is False and result['normalization_attempts_started']==0
    assert not calls and not list((owner/'memory/.state').glob('fixed_invest_source_*.json'))


@pytest.mark.parametrize('when', ['after_claim', 'before_dispatch'])
def test_report_revoked_after_selection_never_reaches_the_provider(owner, monkeypatch, when):
    from openinvest.core.memory_store import MemoryStore
    from openinvest.db.event_store import EventStore
    from openinvest.services import event_normalizer

    monkeypatch.setattr('openinvest.db.event_store.DB_PATH', str(owner / 'db/events.db'))
    item = captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    monkeypatch.setattr('openinvest.utils.llm.get_llm_config_safe', lambda **kwargs: ('synthetic', '', 'test', 'test'))
    # Use the real binding, normalization planner and dispatch checks.
    monkeypatch.setattr(event_normalizer, '_call_flash_batch', lambda *a, **k: pytest.fail('revoked input dispatched'))
    artifact = 'source_report:' + source_reporting.source_fingerprint(source_reporting.from_input(item))
    gate = Eligibility(owner)
    if when == 'after_claim':
        state_set = MemoryStore.state_set
        def revoke_after_claim(self, key, value):
            result = state_set(self, key, value)
            if key.startswith('fixed_invest_source_'):
                gate.revoke(artifact, 'withdrawn after claim')
            return result
        monkeypatch.setattr(MemoryStore, 'state_set', revoke_after_claim)
    else:
        plan = EventStore.normalization_input
        def revoke_after_planning(self, source):
            result = plan(self, source)
            assert result['status'] == 'normalize'
            gate.revoke(artifact, 'withdrawn between plan and dispatch')
            return result
        monkeypatch.setattr(EventStore, 'normalization_input', revoke_after_planning)
    with pytest.raises(EvidenceIntegrityError):
        jobs.sentinel()
    receipt = json.loads((owner / 'memory/.state' / ('fixed_invest_source_' + item['source_snapshot_id'] + '.json')).read_text())
    assert receipt['phase'] == 'started'
    jobs.sentinel()   # no paid regeneration


def test_already_corrupt_queue_is_classified_before_selection(owner, monkeypatch):
    item = captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    with sqlite3.connect(owner / 'db/source_snapshots.sqlite') as connection:
        connection.execute('UPDATE raw_input_snapshots SET payload=? WHERE id=?', ('{}', item['source_snapshot_id']))
    result = jobs.sentinel()
    assert result['status'] == 'review_required'
    assert result['normalization_attempts_started'] == result['new_model_calls'] == 0
    assert result['pending_sources_observed'] is None


def test_withdrawn_source_missing_from_pending_is_not_a_completion(owner, monkeypatch):
    from openinvest.core.memory_store import MemoryStore
    from openinvest.services.agent_queue import pending_news_items

    item = captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    snapshot = item['source_snapshot_id']
    claim = MemoryStore.state_set

    def withdraw_after_claim(self, key, value):
        result = claim(self, key, value)
        if key.startswith('fixed_invest_source_'):
            Eligibility(owner).revoke('source_snapshot:' + snapshot, 'withdrawn before binding')
        return result

    monkeypatch.setattr(MemoryStore, 'state_set', withdraw_after_claim)
    result = jobs.sentinel()
    assert pending_news_items() == [] and result['normalized']['status'] == 'error'
    receipt = json.loads((owner / 'memory/.state' / ('fixed_invest_source_' + snapshot + '.json')).read_text())
    assert receipt['phase'] == 'unresolved' and receipt['source_disposition'] is None
    assert result['unresolved_sources_not_regenerated'] == 1


@pytest.mark.parametrize('disposition', ['stored_or_duplicate', 'audit_only', 'dismissed'])
def test_acknowledgement_requires_recorded_source_disposition(owner, monkeypatch, disposition):
    from openinvest.services.agent_queue import acknowledge_news_source, set_news_status

    item = captured_sina(monkeypatch)
    monkeypatch.setattr('openinvest.services.news_collection.collect', lambda **kwargs: {'status': 'ok'})
    snapshot = item['source_snapshot_id']

    def finish(items, **kwargs):
        if disposition == 'dismissed':
            set_news_status(snapshot, disposition)
        else:
            acknowledge_news_source(snapshot, 'synthetic-event', disposition)
        return {'status': 'ok', 'ingested': 0}

    monkeypatch.setattr('openinvest.services.event_ingest.ingest_events', finish)
    jobs.sentinel()
    receipt = json.loads((owner / 'memory/.state' / ('fixed_invest_source_' + snapshot + '.json')).read_text())
    if disposition == 'dismissed':
        assert receipt['phase'] == 'unresolved'
    else:
        assert receipt['phase'] == 'acknowledged' and receipt['source_disposition'] == disposition
