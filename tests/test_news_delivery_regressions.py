"""The current feed, historical coverage and ledger notifications are independent."""
from datetime import timedelta
from unittest.mock import Mock
import json

import pytest
import requests

from openinvest.services import news_collection as feeds
from openinvest.services.notification_outbox import NotificationOutbox
from openinvest.core.memory_store import MemoryStore
from tests.test_news_collection_coverage import local, page, NOW
from tests.test_price_sentinel import pipeline


def response(body, code=200):
    resp = Mock(status_code=code)
    resp.__enter__ = Mock(return_value=resp)
    resp.__exit__ = Mock(return_value=False)
    resp.iter_content.return_value = iter([body])
    return resp


@pytest.mark.parametrize('channel', ['global-channel', 'a-stock-channel', 'hk-stock-channel'])
def test_live_endpoint_keeps_channel_and_cursor(channel):
    session = Mock()
    body = page('wire', NOW)
    session.get.return_value = response(body)
    url, result = feeds.fetch_page('wscn:' + channel, 128, session=session)
    assert url == f'https://api-one-wscn.awtmt.com/apiv1/content/lives?channel={channel}&client=pc&limit=80&cursor=128'
    assert result == body and session.get.call_args.kwargs['allow_redirects'] is False


def test_sina_retry_discards_partial_body_and_keeps_page(monkeypatch):
    monkeypatch.setattr(feeds.time, 'sleep', lambda _: None)
    session = Mock()
    def broken():
        yield b'partial'
        raise requests.exceptions.ChunkedEncodingError()
    interrupted = response(b'')
    interrupted.iter_content.return_value = broken()
    session.get.side_effect = [requests.Timeout(), interrupted, response(b'complete')]
    url, body = feeds.fetch_page('sina:152', 680, session=session)
    assert url.startswith('https://zhibo.sina.com.cn/api/zhibo/feed?page=680&')
    assert body == b'complete'
    assert [c.args[0] for c in session.get.call_args_list] == [url] * 3


def test_no_retries_after_deadline_or_on_certificate_and_http_errors():
    session = Mock()
    with pytest.raises(TimeoutError):
        feeds.fetch_page('sina:152', None, deadline=0, session=session)
    session.get.assert_not_called()
    session.get.return_value = response(b'denied', 403)
    with pytest.raises(ValueError, match="source_http_status_403"):
        feeds.fetch_page('sina:152', None, session=session)
    session.get.assert_called_once()
    session.get.side_effect = requests.exceptions.SSLError('invalid certificate')
    with pytest.raises(requests.exceptions.SSLError):
        feeds.fetch_page('sina:152', None, session=session)
    assert session.get.call_count == 2


def test_live_head_paginates_and_never_certifies_the_unfinished_gap(local):
    root = local.root / '.source_collection'
    root.mkdir(parents=True, exist_ok=True)
    last = (NOW - timedelta(hours=1)).isoformat()
    old = (NOW - timedelta(days=20)).isoformat()
    marker = dict(live_through=last, observed_at=last, pending=True, coverage_started_at=old, window_start=old,
                  complete_through=old, window_end=(NOW-timedelta(days=19)).isoformat(), next_cursor=90)
    (root / 'coverage.json').write_text(json.dumps({'schema':1, 'sources':{'wscn:test':marker}}))
    calls = []
    def fetch(source, cursor):
        calls.append(cursor)
        minutes, after = {None:(30, 10), 10:(65, 20), 90:(12000, 100)}[cursor]
        return "https://source.invalid/feed", page(str(cursor), NOW-timedelta(minutes=minutes), cursor=after)
    result = feeds.collect(store=local, now=NOW, max_pages=3, fetcher=fetch)
    assert calls == [None, 10, 90]
    assert result['live_status'] == 'ok' and result['status'] == 'coverage_incomplete'
    assert result['historical_backfill_required'] and not result['quiet_window_certified']
    state = result['sources']['wscn:test']
    assert state['complete_through'] == old and state['next_cursor'] == 100
    assert state['live_through'] == NOW.isoformat() and state['live_from'] == last

    def fail(*_):
        raise TimeoutError('offline')
    failed = feeds.collect(store=local, now=NOW+timedelta(hours=1), fetcher=fail)
    assert failed['live_status'] == 'coverage_incomplete'
    assert failed['sources']['wscn:test']['live_through'] == NOW.isoformat()
    assert failed['sources']['wscn:test']['next_cursor'] == 100


def test_untouched_disabled_and_superseded_never_expire_as_missed(tmp_path, monkeypatch):
    monkeypatch.delenv('INVEST_EVENT_ALERT', raising=False)
    box = NotificationOutbox(MemoryStore(tmp_path/'memory'))
    sent = []
    ids = [box.enqueue(pol, {}, category='event', policy=pol, now=NOW) for pol in ['events','decision','risk']]
    with box.connection() as db:
        db.execute("UPDATE deliveries SET status='suppressed' WHERE notification_id=?", (ids[2],))
    box.flush(now=NOW+timedelta(days=2), sender=lambda *args:sent.append(args))
    assert not sent
    for ident, state in zip(ids,['disabled','expired','suppressed'],strict=True):
        receipt=box.receipt(ident)
        assert not receipt['accepted']
        assert all(ch['status']==state for ch in receipt['channels'].values())


def test_decision_only_does_not_disable_the_committee(pipeline, monkeypatch):
    from openinvest.jobs import price_sentinel
    from openinvest.services.analysis_dispatch import dispatch_followups
    monkeypatch.setenv('INVEST_DECISION_NOTICES_ONLY','1')
    price_sentinel.run(dry_run=False)
    box = pipeline.box()
    box.flush(now=pipeline.now, sender=lambda *a: pytest.fail("raw signal delivered"))
    dispatch_followups(box, now=pipeline.now)
    dispatch_followups(box, now=pipeline.now)
    assert pipeline.trigger.call_count == 1
    with box.connection() as db:
        assert db.execute('SELECT count(*) FROM deliveries WHERE status="disabled"').fetchone()[0] == 2
    ident=box.enqueue('reviewed', {'subject':'reviewed','plain':'result','discord':'result','html':'result'},
                      category='committee_result', policy='decision', now=pipeline.now)
    box.flush(only_id=ident,now=pipeline.now,sender=lambda *a: True)
    assert box.receipt(ident)['accepted']

def test_incomplete_history_is_still_reported_when_all_live_heads_are_current(tmp_path, monkeypatch):
    from openinvest.jobs import fixed_invest
    import openinvest.core.memory_store as memory
    monkeypatch.setattr(memory, 'MEMORY_ROOT', tmp_path/'memory')
    monkeypatch.setenv('INVEST_REASONING_BY','backend')
    coverage={'status':'coverage_incomplete','live_status':'ok','historical_backfill_required':True,
              'sources':{name:{'live_covered':True} for name in feeds.SOURCES},'quiet_window_certified':False}
    monkeypatch.setattr(feeds,'collect',lambda **kwargs:coverage)
    result=fixed_invest.sentinel()
    assert result['status']=='ok' and result['coverage']['status']=='coverage_incomplete'
    assert result['coverage']['historical_backfill_required'] and not result['coverage']['quiet_window_certified']
    coverage['sources']['sina:152']['live_covered']=False
    assert fixed_invest.sentinel()['status']=='degraded'
    del coverage['sources']['sina:152']
    assert fixed_invest.sentinel()['status']=='degraded'


def test_missing_legacy_deadline_cannot_consume_a_fresh_analysis_slot(tmp_path, monkeypatch):
    from openinvest.services import analysis_dispatch
    from openinvest.core.config import load_config
    box=NotificationOutbox(MemoryStore(tmp_path/'memory'))
    age=load_config().event.rag_window_days+1
    spec={'symbols':['SYNTHETIC'],'event_ids':[]}
    old=box.enqueue('old',{'followup':spec},policy='events',category='event',now=NOW-timedelta(days=age))
    uncertain=box.enqueue('uncertain',{'followup':spec},policy='events',category='event',now=NOW-timedelta(days=age))
    with box.connection() as db:
        db.execute("UPDATE followups SET status='unknown' WHERE notification_id=?", (uncertain,))
    monkeypatch.setattr('openinvest.services.event_trigger.reserve_analysis', lambda *a,**kw:pytest.fail('attempted charge'))
    analysis_dispatch.dispatch_followups(box,now=NOW)
    with box.connection() as db:
        rows={r['notification_id']:dict(r) for r in db.execute('SELECT * FROM followups')}
    assert rows[old]['status']=='expired' and rows[old]['attempts']==0
    assert rows[uncertain]['status']=='unknown'


@pytest.mark.parametrize("delay, lost_reply, legacy", [(0, False, False), (25, False, False), (25, True, False), (25, False, True)])
def test_verified_hold_reaches_owner_but_never_raw_news(tmp_path, monkeypatch, delay, lost_reply, legacy):
    from datetime import datetime, timezone
    from openinvest.core.evidence_eligibility import digest, Eligibility
    from openinvest.core.config import set_config_override
    from openinvest.services.analysis_dispatch import dispatch_followups
    from openinvest.services.event_notifier import send_event_alert_receipt
    from openinvest.jobs.notification_delivery import reconcile_decisions, verified_signal_hold
    from openinvest.core import decision_evidence as evidence
    from openinvest.core.evidence_eligibility import Eligibility
    from openinvest.core.runner.event_format import EventBrief
    from openinvest.db.event_store import EventStore
    from openinvest.services import agent_queue
    from tests.integrity_helpers import approve_event_reporting

    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    store.write("portfolio", "portfolio", {"cash": {"CNY": 0}, "holdings": []}, "")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": "TEST"}]}, "")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setenv("INVEST_DECISION_NOTICES_ONLY", "1")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    set_config_override({"event": {"email_mode": "daily_and_risk", "enabled": True}})
    calls=[]
    def submit(**kw):
        calls.append(kw)
        if lost_reply:
            raise TimeoutError("HTTP response lost")
        return "mock-http-task"
    monkeypatch.setattr("openinvest.services.event_trigger._trigger_committee", submit)
    symbol = "TEST"
    now = lambda: datetime.now(timezone.utc)
    box = NotificationOutbox(store)
    index = EventStore(str(tmp_path / "db/events.db"))
    try:
        _, eid = index.upsert_event({"one_line_claim": "Synthetic source event", "ts": now().isoformat(),
                                    "stance": "risk", "severity": "high", "affected_symbols": [symbol]})
        approve_event_reporting(index, eid)
        event = index.get_event(eid)
        version = event["_version_id"]
    finally:
        index.conn.close()
    notice = send_event_alert_receipt(
        [event], risk_alert=True, dispatch=False, store=store, now=now()-timedelta(hours=delay),
        followup={"symbols":[symbol],"event_ids":[eid]},
    )
    assert not notice["accepted"] and all(d["status"]=="disabled" for d in notice["channels"].values())
    if legacy:
        with box.connection() as db:
            db.execute("UPDATE notifications SET policy='risk',payload=json_remove(payload,'$.followup.valid_until')")
    dispatch_followups(box, now=now())
    dispatch_followups(box, now=now())
    assert len(calls)==1
    brief = EventBrief("Synthetic source event", {eid: version})
    bindings = agent_queue.bind_context_requests(store.root, symbol, brief, now().isoformat())
    assert len(bindings)==1 and bindings[0]["event_versions"]=={eid:version}
    ctx = evidence.prepare_context(store.root, symbol, {"event_brief": brief, "trigger_requests": bindings})
    proposal = {"verdict": "HOLD", "decision_status": "READY", "hold_reason": "maintain_position",
                "alloc_cny": 0, "reasoning_review": {"status": "passed"}}
    health = evidence.record_decision(store.root, symbol, {}, proposal, {}, context_id=ctx["context_id"])
    base = store.root / ".evidence"
    # Serialize production-shaped origins only inside this isolated synthetic account.
    for folder, key in (("contexts", "context_id"), ("decisions", "decision_id")):
        path = base / folder / (health[key] + ".json")
        record = json.loads(path.read_text())
        record["payload"]["origin"] = "prospective"
        record["sha256"] = digest(record["payload"])
        path.write_text(json.dumps(record))
        if folder == "decisions":
            health["evidence_sha256"] = record["sha256"]
    at = now()
    text = (f"**Run at**: {at.isoformat()}\n**Verdict**: HOLD (confidence 0.6)\n## Input Health\n"
            + "```json\n" + json.dumps(health) + "\n```")
    immutable = base / "transcripts" / (health["decision_id"] + ".md")
    immutable.parent.mkdir(parents=True)
    immutable.write_text(text)
    evidence._write_once(immutable.with_suffix(".json"), {"text": text})
    latest = store.root / ".committee" / at.date().isoformat() / "TEST.md"
    latest.parent.mkdir(parents=True)
    latest.write_text(text)
    assert agent_queue.acknowledge_context_decision(store.root, ctx["context_id"], health["decision_id"]) == 1
    assert reconcile_decisions(store, box, now=now()) == 1
    with box.connection() as c:
        payload=json.loads(c.execute("SELECT payload FROM notifications WHERE category='committee_result'").fetchone()[0])
    assert payload["reviewed_signal_hold"] and payload["reviewed_signal_trigger"]["notification_id"]==notice["notification_id"]
    assert "Synthetic source event" not in payload["discord"]
    Eligibility(tmp_path).revoke("event:" + eid, "synthetic correction")
    assert verified_signal_hold(store, health["decision_id"], symbol, now=now()) is None


def test_decision_only_suppresses_legacy_messages_before_limit_and_never_replays_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("INVEST_DECISION_NOTICES_ONLY", "0")
    monkeypatch.setenv("INVEST_EVENT_ALERT", "1")
    box = NotificationOutbox(MemoryStore(tmp_path/"memory"))
    raw = {"plain":"raw", "discord":"raw", "html":"raw", "subject":"raw"}
    old = [box.enqueue(str(i), raw, category="event", policy="events", now=NOW) for i in range(24)]
    with box.connection() as db:
        for ident, state in zip(old, ("unknown", "accepted", "sending")):
            db.execute("UPDATE deliveries SET status=?,lease_until=? WHERE notification_id=? AND channel='discord'",
                       (state, NOW.timestamp()+60, ident))
    monkeypatch.setenv("INVEST_DECISION_NOTICES_ONLY", "1")
    sent=[]
    current = box.enqueue("decision", {"subject":"result"}, category="committee_result", policy="decision", now=NOW)
    box.flush(now=NOW, limit=1, sender=lambda channel,payload: sent.append(payload["subject"]) or True)
    assert sent == ["result", "result"] and box.receipt(current)["accepted"]
    assert [box.receipt(ident)["channels"]["discord"]["status"] for ident in old[:4]] == [
        "unknown", "accepted", "sending", "suppressed"]
    box.flush(now=NOW+timedelta(days=2), sender=lambda *_:pytest.fail("unconfirmed replay"))
    assert [box.receipt(ident)["channels"]["discord"]["status"] for ident in old[:4]] == [
        "unknown", "accepted", "unknown", "suppressed"]


def test_live_page_priority_and_failed_checkpoint(local):
    root = local.root / ".source_collection"
    root.mkdir(parents=True, exist_ok=True)
    old = (NOW-timedelta(days=20)).isoformat()
    marker = dict(observed_at=(NOW-timedelta(minutes=5)).isoformat(), pending=True, pages=0,
                  error="TimeoutError", coverage_started_at=old, window_start=old,
                  complete_through=old, window_end=(NOW-timedelta(days=19)).isoformat(), next_cursor=90)
    state = root/"coverage.json"
    def fetch(source, cursor):
        calls.append(cursor)
        age, following = {None:(20,10), 10:(75,20), 20:(125,30)}[cursor]
        return "https://source.invalid/feed", page(str(cursor), NOW-timedelta(minutes=age), cursor=following)
    for prior_success in (False, True):
        calls=[]
        if prior_success:
            marker["live_through"] = (NOW-timedelta(hours=2)).isoformat()
        state.write_text(json.dumps({"schema":1, "sources":{"wscn:test":marker}}))
        result = feeds.collect(store=local, now=NOW, max_pages=3, fetcher=fetch)
        assert calls==[None,10,20]
        assert result["sources"]["wscn:test"]["live_covered"] is prior_success
        assert result["sources"]["wscn:test"]["next_cursor"]==90
        assert not result["quiet_window_certified"]


def test_interrupted_wire_head_keeps_partial_scan(local):
    root = local.root / ".source_collection"
    root.mkdir(parents=True, exist_ok=True)
    old = (NOW-timedelta(days=20)).isoformat()
    scan = dict(until=(NOW-timedelta(hours=1)).isoformat(),
                oldest=(NOW-timedelta(hours=2)).isoformat(), cursor=30)
    marker = dict(live_through=(NOW-timedelta(hours=5)).isoformat(), live_scan=scan,
                  pending=True, coverage_started_at=old, window_start=old,
                  complete_through=old, window_end=(NOW-timedelta(days=19)).isoformat(), next_cursor=90)
    (root / "coverage.json").write_text(json.dumps({"schema":1, "sources":{"wscn:test":marker}}))
    def timeout(*args):
        raise TimeoutError("head unavailable")
    result = feeds.collect(store=local, now=NOW, fetcher=timeout)
    assert result["sources"]["wscn:test"]["live_scan"] == scan
    assert result["live_status"] == "coverage_incomplete"
    calls = []
    def resume(source, cursor):
        calls.append(cursor)
        minutes, following = {None:(65,10), 30:(330,40), 90:(20000,100)}[cursor]
        return "https://source.invalid/feed", page(str(cursor),NOW-timedelta(minutes=minutes),cursor=following)
    result = feeds.collect(store=local, now=NOW+timedelta(minutes=5), max_pages=3, fetcher=resume)
    assert calls == [None,30,90]
    assert result["live_status"] == "ok" and result["historical_backfill_required"]
    assert "live_scan" not in result["sources"]["wscn:test"]


def test_channel_selection_does_not_reset_an_unknown_sibling(tmp_path, monkeypatch):
    box = NotificationOutbox(MemoryStore(tmp_path / 'memory'))
    item = box.enqueue('separate', {'plain':'fact','discord':'fact','html':'fact','subject':'fact'},
                       category='test',policy='decision',now=NOW)
    with box.connection() as db:
        db.execute("UPDATE deliveries SET status='unknown' WHERE channel='email'")
    box.flush(now=NOW,sender=lambda *_: True)
    assert box.receipt(item)['channels']['email']['status']=='unknown'
