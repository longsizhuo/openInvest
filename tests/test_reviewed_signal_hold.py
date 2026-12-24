"""Only an exact source-bound completed signal review may announce HOLD."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

import pytest

from openinvest.core.config import set_config_override
from openinvest.core.evidence_eligibility import digest
from openinvest.core.memory_store import MemoryStore
from openinvest.jobs.notification_delivery import reconcile_decisions, verified_signal_hold
from openinvest.services.notification_outbox import NotificationOutbox


@pytest.fixture
def bound(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    store = MemoryStore(tmp_path / "memory")
    box = NotificationOutbox(store)
    symbol, did, cid, request, event = "TEST", "a"*32, "b"*32, "q123", "synthetic-event"
    def moment(minutes):
        return (now - timedelta(minutes=minutes)).isoformat()
    def seal(folder, ident, payload):
        path = store.root / ".evidence" / folder / (ident + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sha256": digest(payload), "payload": payload}))
    binding = {"request_id": request, "symbol": symbol, "event_versions": {event: 3}, "queued_at": moment(4)}
    context = {"context_id": cid, "symbol": symbol, "prepared_at": moment(3), "origin": "prospective",
               "source_event_versions": {event: 3}, "inputs": {"trigger_requests": [binding]}}
    seal("contexts", cid, context)
    decision = {"decision_id": did, "context_id": cid, "symbol": symbol, "origin": "prospective",
                "recorded_at": moment(2), "validated_proposal": {"verdict": "HOLD", "decision_status": "READY",
                "hold_reason": "wait_for_edge", "market_assessment": {"support": "Synthetic mixed evidence."}}}
    seal("decisions", did, decision)
    health = {"decision_id": did, "evidence_sha256": digest(decision)}
    text = f"**Run at**: {moment(2)}\n**Verdict**: HOLD (confidence 0.6)\n## Input Health\n```json\n{json.dumps(health)}\n```"
    seal("transcripts", did, {"text": text})
    md = store.root / ".committee" / moment(2)[:10] / (symbol + ".md")
    md.parent.mkdir(parents=True)
    md.write_text(text)
    ack = store.root / ".agent_queue/committee_completions.jsonl"
    ack.parent.mkdir(parents=True)
    ack.write_text(json.dumps({**binding, "decision_id": did, "context_id": cid, "completed_at": moment(1)}) + "\n")
    source = {"followup": {"symbols": [symbol], "event_ids": [event]},
              "events": [{"event_id": event, "affected_symbols": [symbol], "stance": "opportunity"}]}
    with sqlite3.connect(store.data_root / "db/events.db") as db:
        db.execute("CREATE TABLE event_versions(id INTEGER, event_id TEXT, payload_json TEXT)")
        db.execute("INSERT INTO event_versions VALUES(3,?,?)", (event, json.dumps(source["events"][0])))
    original = box.enqueue("market:synthetic", source, category="market_opportunity", policy="opportunity",
                           now=now - timedelta(minutes=5))
    with box.connection() as db:
        db.execute("UPDATE followups SET submitted=?,submitted_causes=?,status='queued' WHERE notification_id=?",
                   (json.dumps({symbol: "queued:" + request}), json.dumps({symbol: {event: 3}}), original))
    # Current-source qualification is independently exercised by its actual integrity suite.
    # Control its answer here to isolate the event/request/decision attribution contract.
    state = SimpleNamespace(current=True)
    def current(*args, **kwargs):
        return state.current
    monkeypatch.setattr("openinvest.core.decision_evidence.current_decision", current)
    set_config_override({"event": {"email_mode": "daily_and_signals"}})
    return SimpleNamespace(**locals())


def test_completed_hold_is_deduplicated_and_explains_the_final_proposal(bound):
    b = bound
    reconcile_decisions(b.store, b.box, now=b.now)
    reconcile_decisions(b.store, b.box, now=b.now)
    with b.box.connection() as db:
        rows = db.execute("SELECT payload FROM notifications WHERE category='committee_result'").fetchall()
    assert len(rows) == 1
    result = json.loads(rows[0][0])
    assert result["reviewed_signal_hold"] is True and result["decision_quality"] is False
    assert "等待更明确的入场依据" in result["plain"] and "Synthetic mixed evidence." in result["plain"]
    binding = result["reviewed_signal_trigger"]
    assert binding == {"notification_id": b.original, "request_id": b.request, "event_id": b.event,
                       "event_version": 3, "category": "market_opportunity", "decision_sha256": digest(b.decision)}
    assert verified_signal_hold(b.store, b.did, b.symbol, now=b.now, expected_trigger=binding) == binding
    assert not verified_signal_hold(b.store, b.did, b.symbol, now=b.now,
                                     expected_trigger={**binding, "event_version": 4})
    b.state.current = False  # e.g. the source was revoked since reconciliation
    assert not verified_signal_hold(b.store, b.did, b.symbol, now=b.now, expected_trigger=binding)


@pytest.fixture
def bound_plan(bound):
    b = bound
    plan = {"plan_id": "c" * 32, "purpose": "review", "state": "triggered", "parent_decision_id": "d" * 32,
            "artifact_sha256": "e" * 64, "trigger_observation_sha256": "f" * 64}
    source = {"plan_scope": b.box.scope, "plan_symbol": b.symbol,
              "plan_causes": [[plan["plan_id"], "triggered"]], "plan_bindings": [plan]}
    b.binding.update(event_versions={}, plan_source=source)
    b.context["source_event_versions"] = {}
    b.context["source_plan_states"] = {plan["plan_id"]: "e" * 64}
    b.context["inputs"]["source_plan_bindings"] = [plan.copy()]
    b.seal("contexts", b.cid, b.context)
    b.ack.write_text(json.dumps({**b.binding, "decision_id": b.did, "context_id": b.cid,
                                 "completed_at": b.moment(1)}) + "\n")
    request_path = b.ack.with_name("committees.jsonl")
    followup = {"symbols": [b.symbol], "event_ids": [], "valid_until": (b.now + timedelta(minutes=5)).timestamp()}
    request_path.write_text(json.dumps({"id": b.request, "symbols": [b.symbol], "event_ids": [],
                                        "plan_source": source, "queued_at": b.binding["queued_at"],
                                        "valid_until": followup["valid_until"]}) + "\n")
    b.plan_notice = b.box.enqueue("plan:synthetic", {**source, "followup": followup},
                                  category="plan_review", policy="decision", now=b.now - timedelta(minutes=5))
    with b.box.connection() as db:
        db.execute("UPDATE followups SET submitted=?,status='queued' WHERE notification_id=?",
                   (json.dumps({b.symbol: "queued:" + b.request}), b.plan_notice))
    b.plan_request = request_path
    return b


def test_exact_plan_review_hold_notifies_in_neutral_language(bound_plan):
    b = bound_plan
    reconcile_decisions(b.store, b.box, now=b.now)
    reconcile_decisions(b.store, b.box, now=b.now)
    with b.box.connection() as db:
        rows = db.execute("SELECT payload FROM notifications WHERE category='committee_result'").fetchall()
    assert len(rows) == 1
    result = json.loads(rows[0][0])
    trigger = {"notification_id": b.plan_notice, "request_id": b.request, "category": "plan_review",
               "plan_source": b.binding["plan_source"], "decision_sha256": digest(b.decision)}
    assert result["reviewed_signal_trigger"] == trigger
    assert "计划复核完成" in result["plain"] and "机会信号复核完成" not in result["plain"]
    assert verified_signal_hold(b.store, b.did, b.symbol, now=b.now, expected_trigger=trigger) == trigger
    b.state.current = False
    assert not verified_signal_hold(b.store, b.did, b.symbol, now=b.now, expected_trigger=trigger)


@pytest.mark.parametrize("hold_reason, detail", [
    ("wait_for_entry_quote", "等待符合入场条件的银行报价"),
    ("wait_for_market_evidence", "等待新的市场证据"),
])
def test_plan_hold_preserves_the_choice_and_cost_of_waiting(bound_plan, hold_reason, detail):
    b = bound_plan
    previous_digest = digest(b.decision)
    b.decision["validated_proposal"].update(
        hold_reason=hold_reason,
        alternatives=[
            {"kind": "ADD", "support": "This alternative was not selected."},
            {"kind": "HOLD_EXISTING", "support": "The repair covered only part of the prior drop.",
             "counterevidence": "Waiting may lose the lower bank ask."},
        ],
        reasoning_review={"status": "passed"},
    )
    b.seal("decisions", b.did, b.decision)
    transcript = b.text.replace(previous_digest, digest(b.decision))
    b.seal("transcripts", b.did, {"text": transcript})
    b.md.write_text(transcript)

    assert reconcile_decisions(b.store, b.box, now=b.now) == 1
    with b.box.connection() as db:
        result, = db.execute("SELECT payload FROM notifications WHERE category='committee_result'").fetchone()
    payload = json.loads(result)
    assert payload["decision_direction"] == "HOLD" and payload["reviewed_signal_hold"] is True
    assert detail in payload["plain"]
    assert "The repair covered only part of the prior drop." in payload["plain"]
    assert "Waiting may lose the lower bank ask." in payload["plain"]
    assert "This alternative was not selected." not in payload["plain"]


def test_marked_coordinator_plan_hold_requires_the_original_notification(bound_plan):
    b = bound_plan
    b.binding["source_notification_id"] = b.plan_notice
    b.seal("contexts", b.cid, b.context)
    request = json.loads(b.plan_request.read_text())
    b.plan_request.write_text(json.dumps({**request, "source_notification_id": b.plan_notice, "event_versions": {}}) + "\n")
    b.ack.write_text(json.dumps({**b.binding, "decision_id": b.did, "context_id": b.cid,
                                 "completed_at": b.moment(1)}) + "\n")
    previous_digest = digest(b.decision)
    b.decision["input_health"] = {"entry": "coordinator"}
    b.seal("decisions", b.did, b.decision)
    text = b.text.replace(previous_digest, digest(b.decision))
    b.seal("transcripts", b.did, {"text": text})
    b.md.write_text(text)
    with b.box.connection() as db:
        payload = json.loads(db.execute("SELECT payload FROM notifications WHERE id=?", (b.plan_notice,)).fetchone()[0])
        db.execute("UPDATE followups SET submitted='{}',status='pending' WHERE notification_id=?", (b.plan_notice,))
    other = b.box.enqueue("plan:synthetic-other-notification", payload, category="plan_review", policy="decision",
                          now=b.now - timedelta(minutes=6))
    submitted = json.dumps({b.symbol: "queued:" + b.request})
    with b.box.connection() as db:
        db.execute("UPDATE followups SET submitted=?,status='queued' WHERE notification_id=?", (submitted, other))
    assert verified_signal_hold(b.store, b.did, b.symbol, now=b.now) is None
    with b.box.connection() as db:
        db.execute("UPDATE followups SET submitted=?,status='queued' WHERE notification_id=?", (submitted, b.plan_notice))
    assert verified_signal_hold(b.store, b.did, b.symbol, now=b.now)["notification_id"] == b.plan_notice


def test_unknown_http_receipt_requires_an_exact_durable_request_and_real_completion(bound_plan):
    b = bound_plan
    with b.box.connection() as db:
        db.execute("UPDATE followups SET submitted='{}',reserved=?,status='unknown' WHERE notification_id=?",
                   (json.dumps([b.symbol]), b.plan_notice))
    assert not verified_signal_hold(b.store, b.did, b.symbol, now=b.now)
    request = json.loads(b.plan_request.read_text())
    request.update(source_notification_id=b.plan_notice, event_versions={})
    b.plan_request.write_text(json.dumps(request) + '\n')
    trigger = verified_signal_hold(b.store, b.did, b.symbol, now=b.now)
    assert trigger['notification_id'] == b.plan_notice and trigger['request_id'] == b.request
    with b.box.connection() as db:
        assert db.execute('SELECT status FROM followups WHERE notification_id=?', (b.plan_notice,)).fetchone()[0] == 'unknown'
    b.ack.write_text('')
    assert not verified_signal_hold(b.store, b.did, b.symbol, now=b.now)


@pytest.mark.parametrize("status, extra, health, reason", [
    ("REVIEW_REQUIRED", {"scenario_validation": {"errors": [
        {"code": "unrecognized_cio_json_fields"}, {"code": "scenario_unit_mismatch"},
    ]}}, {}, "情景报价与持仓的计价单位或币种不一致"),
    ("DATA_UNTRUSTED", {}, {"input_errors": ["macro_input_unavailable"]}, "缺少有效的宏观行情数据"),
    ("REVIEW_REQUIRED", {"reasoning_review": {
        "status": "failed", "checks": {"time_and_units": "failed"},
        "issues": [{"code": "arithmetic_or_unit_error"}],
    }}, {}, "时间或计量单位错误"),
    ("REVIEW_REQUIRED", {"reasoning_review": {
        "status": "invalid_response", "error": "review_note_scope",
    }}, {}, "附注未通过格式或原文核验"),
])
def test_quality_alert_explains_the_failed_gate_without_repeating_a_hold(bound, status, extra, health, reason):
    from openinvest.services.notification_outbox import decision_quality_payload

    b = bound
    b.decision.update(input_health=health, validated_proposal={
        "verdict": "HOLD", "hold_reason": "wait_for_edge", "decision_status": status, **extra,
    })
    b.seal("decisions", b.did, b.decision)
    notice = decision_quality_payload({"decision_id": b.did, "context_id": b.cid}, store=b.store)
    assert notice["plain"].startswith(b.symbol + " ")
    assert reason in notice["plain"] and "当前没有可执行建议" in notice["discord"]
    assert "HOLD" not in str(notice) and "wait_for_edge" not in str(notice)
    wrong = decision_quality_payload({"decision_id": b.did, "context_id": "c"*32}, store=b.store)
    assert reason not in str(wrong)


def test_quality_notice_rebuilds_a_specific_reason_from_the_decision_seal(bound):
    from openinvest.services.notification_outbox import validated_delivery_payload

    b = bound
    private_text = 'unverified private amount 987654 and arbitrary trade instruction'
    b.decision['validated_proposal'] = {
        'verdict': 'TRIM', 'decision_status': 'REVIEW_REQUIRED',
        'reasoning_review': {'status': 'needs_review', 'issues': [
            {'code': 'arithmetic_or_unit_error', 'claim_quote': private_text},
        ]},
    }
    b.seal('decisions', b.did, b.decision)
    assert reconcile_decisions(b.store, b.box, now=b.now) == 1
    with b.box.connection() as db:
        payload = json.loads(db.execute(
            "SELECT payload FROM notifications WHERE category='decision_quality'"
        ).fetchone()[0])
    assert '独立复核发现计算或计量单位问题' in payload['plain']
    assert 'TRIM' not in str(payload) and private_text not in str(payload)
    assert validated_delivery_payload(b.store, {**payload, 'plain': private_text})['plain'] == payload['plain']

    sealed = b.store.root / '.evidence/decisions' / (b.did + '.json')
    record = json.loads(sealed.read_text())
    record['payload']['validated_proposal']['reasoning_review']['issues'] = []
    sealed.write_text(json.dumps(record))  # Altered after the digest was bound.
    from openinvest.core.evidence_eligibility import EvidenceIntegrityError

    with pytest.raises(EvidenceIntegrityError) as caught:
        validated_delivery_payload(b.store, payload)
    assert private_text not in str(caught.value)


def test_legacy_quality_notice_preserves_structural_reason_across_replacement(bound, monkeypatch):
    b = bound
    monkeypatch.setattr('openinvest.paths.INVEST_ROOT', b.store.data_root)
    b.decision['validated_proposal'] = {
        'verdict': 'HOLD', 'decision_status': 'REVIEW_REQUIRED',
        'reasoning_review': {'status': 'failed', 'contract_error': 'financial_scenario_invalid'},
        'scenario_validation': {'market_citation_validation': {
            'errors': [{'code': 'market_citation_account_reference_forbidden'}],
        }},
    }
    b.seal('decisions', b.did, b.decision)
    original = b.box.enqueue('legacy-quality', {'decision_id': b.did, 'context_id': b.cid,
        'decision_quality': True, 'plain': 'Legacy generic prose'}, category='decision_quality', policy='decision', now=b.now)
    sent = []

    def sender(channel, payload):
        sent.append(payload)
        return True

    b.box.flush(now=b.now, only_id=original, sender=sender)
    assert not sent
    with b.box.connection() as db:
        replacement, = db.execute("SELECT id FROM notifications WHERE category='decision_quality' AND id<>?", (original,))
    b.box.flush(now=b.now + timedelta(seconds=1), only_id=replacement[0], sender=sender)
    assert sent and all(payload['decision_id'] == b.did and payload['context_id'] == b.cid for payload in sent)
    assert all('行情引文与证据的绑定未通过核验' in payload['plain'] and '独立复核' not in payload['plain'] for payload in sent)


@pytest.mark.parametrize("mismatch", ["captured_quote", "captured_state", "ack_scope", "original_queue", "dispatch", "window"])
def test_plan_result_with_mismatched_cause_or_expiry_stays_quiet(bound_plan, mismatch):
    b = bound_plan
    if mismatch == "captured_quote":
        b.context["inputs"]["source_plan_bindings"][0]["trigger_observation_sha256"] = "a" * 64
        b.seal("contexts", b.cid, b.context)
    elif mismatch == "captured_state":
        b.context["source_plan_states"].clear()
        b.seal("contexts", b.cid, b.context)
    elif mismatch == "ack_scope":
        ack = json.loads(b.ack.read_text())
        ack["plan_source"]["plan_scope"] = "someone-else"
        b.ack.write_text(json.dumps(ack) + "\n")
    elif mismatch == "original_queue":
        b.plan_request.write_text("")
    elif mismatch == "dispatch":
        with b.box.connection() as db:
            db.execute("UPDATE followups SET status='dispatching' WHERE notification_id=?", (b.plan_notice,))
    else:
        b.now += timedelta(minutes=6)
    assert not verified_signal_hold(b.store, b.did, b.symbol, now=b.now)


@pytest.mark.parametrize("case", ["ordinary", "risk_mode", "direct", "expired", "superseded", "source_invalid",
                                  "foreign_symbol", "foreign_completion", "changed_version", "other_category",
                                  "different_archived_fact"])
def test_unbound_outdated_or_unrequested_hold_stays_quiet(bound, case):
    b = bound
    if case == "ordinary":
        b.context["inputs"]["trigger_requests"] = []
        b.seal("contexts", b.cid, b.context)
    elif case == "risk_mode":
        set_config_override({"event": {"email_mode": "daily_and_risk"}})
    elif case == "expired":
        b.now += timedelta(days=2)
    elif case == "superseded":
        b.md.write_text("different same-day run")
    elif case == "source_invalid":
        b.state.current = False
    elif case == "foreign_completion":
        b.ack.write_text(b.ack.read_text().replace(b.did, "c"*32))
    elif case == "different_archived_fact":
        with sqlite3.connect(b.store.data_root / "db/events.db") as db:
            db.execute("UPDATE event_versions SET payload_json=?",
                       (json.dumps({**b.source["events"][0], "stance": "neutral"}),))
    else:
        with b.box.connection() as db:
            if case == "changed_version":
                db.execute("UPDATE followups SET submitted_causes=?", (json.dumps({b.symbol: {b.event: 2}}),))
            elif case == "other_category":
                db.execute("UPDATE notifications SET category='event'")
            else:
                submitted = ({"OTHER": "queued:" + b.request} if case == "foreign_symbol"
                             else {b.symbol: "direct-backend-task"})
                db.execute("UPDATE followups SET submitted=?", (json.dumps(submitted),))
    assert reconcile_decisions(b.store, b.box, now=b.now) == 0


def test_queued_risk_review_uses_real_context_validation_and_revocation(tmp_path, monkeypatch):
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
    set_config_override({"event": {"email_mode": "daily_and_signals"}})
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
    original = box.enqueue("source-signal", {"events": [event], "followup": {"symbols": [symbol],
                           "event_ids": [eid]}}, category="market_risk", policy="risk", now=now())
    task = agent_queue.enqueue_committee([symbol], [eid], memory_root=store.root)
    with box.connection() as db:
        db.execute("UPDATE followups SET submitted=?, submitted_causes=?, status='queued' WHERE notification_id=?",
                   (json.dumps({symbol: task}), json.dumps({symbol: {eid: version}}), original))
    brief = EventBrief("Synthetic source event", {eid: version})
    bindings = agent_queue.bind_context_requests(store.root, symbol, brief, now().isoformat())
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
    Eligibility(tmp_path).revoke("event:" + eid, "synthetic correction")
    assert verified_signal_hold(store, health["decision_id"], symbol, now=now()) is None


def _sized_action_fixture(case, *, direction="TRIM"):
    b = case
    b.decision["validated_proposal"] = {
        "verdict": direction, "alloc_cny": 100 if direction == "BUY" else -100,
        "decision_status": "READY", "reasoning_review": {"status": "passed"},
    }
    b.decision["raw_proposal"] = {"cio_memo": "Qualified synthetic rationale"}
    b.seal("decisions", b.did, b.decision)
    return b


def test_sized_plan_result_waits_for_exact_receipt_without_consuming_identity(bound_plan):
    b = _sized_action_fixture(bound_plan)
    ack = b.ack.read_text()
    b.ack.write_text("")
    assert reconcile_decisions(b.store, b.box, now=b.now) == 0
    with b.box.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM notifications WHERE category='committee_result'").fetchone()[0] == 0

    b.ack.write_text(ack)
    assert reconcile_decisions(b.store, b.box, now=b.now) == 1
    with b.box.connection() as db:
        ident, raw = db.execute("SELECT id,payload FROM notifications WHERE category='committee_result'").fetchone()
    payload = json.loads(raw)
    assert payload["reviewed_signal_action"] and payload["reviewed_signal_trigger"]["notification_id"] == b.plan_notice
    assert "计划复核完成，本次建议：TRIM" in payload["plain"] and "Qualified synthetic rationale" in payload["plain"]
    sent = []
    b.box.flush(only_id=ident, now=b.now, sender=lambda channel, body: sent.append((channel, body)) or True)
    assert sorted(channel for channel, _ in sent) == ["discord", "email"]


def _sized_native_receipt(b, *, category="market_opportunity", unknown=False, witness_kind="native_bank_pullback"):
    b = _sized_action_fixture(b, direction="BUY")
    deadline = (b.now + timedelta(minutes=2)).timestamp()
    with b.box.connection() as db:
        payload = json.loads(db.execute("SELECT payload FROM notifications WHERE id=?", (b.original,)).fetchone()[0])
        payload["events"][0]["_market_witness"] = {"kind": witness_kind}
        payload["followup"]["valid_until"] = deadline
        db.execute("UPDATE notifications SET category=?,payload=? WHERE id=?", (category, json.dumps(payload), b.original))
        if unknown:
            db.execute("UPDATE followups SET status='unknown',reserved=?,submitted='{}',submitted_causes='{}' WHERE notification_id=?",
                       (json.dumps([b.symbol]), b.original))
    request = b.ack.with_name("committees.jsonl")
    request.write_text(json.dumps({
        "id": b.request, "symbols": [b.symbol], "queued_at": b.binding["queued_at"],
        "event_ids": [b.event], "event_versions": b.binding["event_versions"],
        "valid_until": deadline, "source_notification_id": b.original,
    }) + "\n")
    return b


@pytest.mark.parametrize("category", ["market_opportunity", "event"])
def test_sized_native_result_rechecks_source_deadline_for_each_channel(bound, category):
    b = _sized_native_receipt(bound, category=category)
    assert reconcile_decisions(b.store, b.box, now=b.now) == 1
    with b.box.connection() as db:
        ident, raw = db.execute("SELECT id,payload FROM notifications WHERE category='committee_result'").fetchone()
    payload = json.loads(raw)
    assert payload["reviewed_signal_action"] and payload["reviewed_signal_trigger"]["event_version"] == 3
    assert "机会信号复核完成，本次建议：BUY" in payload["plain"]
    sent = []
    b.box.flush(only_id=ident, now=b.now + timedelta(minutes=3),
                sender=lambda channel, body: sent.append(channel) or True)
    assert sent == []
    assert all(item["status"] == "suppressed" for item in b.box.receipt(ident)["channels"].values())


def test_sized_native_action_accepts_a_proven_late_completion_after_lost_http_reply(bound):
    b = _sized_native_receipt(bound, unknown=True)
    ack = b.ack.read_text()
    b.ack.write_text("")
    assert reconcile_decisions(b.store, b.box, now=b.now) == 0
    b.ack.write_text(ack)
    assert reconcile_decisions(b.store, b.box, now=b.now) == 1
    with b.box.connection() as db:
        payload = json.loads(db.execute("SELECT payload FROM notifications WHERE category='committee_result'").fetchone()[0])
    assert payload["reviewed_signal_trigger"]["notification_id"] == b.original
    assert payload["reviewed_signal_action"] and not payload["decision_quality"]


def _native_holder_result(bound, monkeypatch, *, category, witness_kind="native_bank_return"):
    b = _sized_native_receipt(bound, category=category, witness_kind=witness_kind)
    b.binding["source_notification_id"] = b.original
    b.seal("contexts", b.cid, b.context)
    b.ack.write_text(json.dumps({**b.binding, "decision_id": b.did, "context_id": b.cid,
                                 "completed_at": b.moment(1)}) + "\n")
    b.decision["validated_proposal"] = {
        "verdict": "ACCUMULATE", "alloc_cny": 0, "decision_status": "REVIEW_REQUIRED",
        "account_execution_unverified": True, "qualification_reason": "account_execution_only",
        "reasoning_review": {"status": "passed", "origin": "backend_api"},
        "holder_direction_display": {"schema": "openinvest.holder_direction.v1", "scope": "confirmed_holder",
            "direction": "ACCUMULATE", "support": "Synthetic market support.",
            "counterevidence": "Synthetic market counterevidence.", "context_id": b.cid,
            "trade_authorized": False, "market_valid_until": (b.now + timedelta(minutes=5)).isoformat()},
    }
    b.decision["input_health"] = {"model": "synthetic-backend-sol"}
    b.seal("decisions", b.did, b.decision)
    b.state.release = None
    monkeypatch.setattr("openinvest.services.holder_direction_release.approved_release", lambda *args: b.state.release)
    return b


@pytest.mark.parametrize(("risk_alert", "expected_category"), [(False, "event"), (True, "market_risk")])
def test_native_holder_addition_accepts_completed_event_with_exact_source(bound, monkeypatch, risk_alert, expected_category):
    from openinvest.jobs.notification_delivery import current_holder_notice
    from openinvest.services.event_notifier import market_notice_route

    category, _ = market_notice_route({}, risk_alert=risk_alert, opportunity_review=True, email_mode="all")
    assert category == expected_category
    b = _native_holder_result(bound, monkeypatch, category=category,
                              witness_kind="native_bank_alert" if risk_alert else "native_bank_return")
    set_config_override({"event": {"email_mode": "all"}})
    assert current_holder_notice(b.store, b.did, b.symbol, now=b.now) is None  # No release approval.
    b.state.release = "e" * 64
    completion = b.ack.read_text()
    b.ack.write_text("")
    assert current_holder_notice(b.store, b.did, b.symbol, now=b.now) is None
    b.ack.write_text(completion)
    assert reconcile_decisions(b.store, b.box, now=b.now) == 1
    with b.box.connection() as db:
        ident, raw = db.execute("SELECT id,payload FROM notifications WHERE category='committee_result'").fetchone()
    notice = json.loads(raw)
    assert notice["direction_only"] and notice["decision_direction"] == "ACCUMULATE"
    assert notice["direction_trigger"] == {"notification_id": b.original, "request_id": b.request,
        "event_id": b.event, "event_version": 3, "category": "market_opportunity"}
    channels = []
    b.box.flush(only_id=ident, now=b.now + timedelta(minutes=3), sender=lambda channel, body: channels.append(channel) or True)
    assert not channels


@pytest.mark.parametrize("cause_problem", ["wrong_notification", "non_native"])
def test_native_holder_addition_refuses_another_origin_even_in_market_category(bound, monkeypatch, cause_problem):
    from openinvest.jobs.notification_delivery import current_holder_notice

    witness_kind = "native_quote_alert" if cause_problem == "non_native" else "native_bank_return"
    b = _native_holder_result(bound, monkeypatch, category="market_opportunity", witness_kind=witness_kind)
    b.state.release = "e" * 64
    if cause_problem == "wrong_notification":
        path = b.ack.with_name("committees.jsonl")
        request = json.loads(path.read_text())
        path.write_text(json.dumps({**request, "source_notification_id": "0" * 64}) + "\n")
    assert current_holder_notice(b.store, b.did, b.symbol, now=b.now) is None


@pytest.mark.parametrize("frozen_marker", [True, False])
def test_native_holder_addition_cannot_use_an_unrelated_legacy_completion(bound, monkeypatch, frozen_marker):
    from openinvest.jobs.notification_delivery import current_holder_notice

    b = _native_holder_result(bound, monkeypatch, category="event")
    b.state.release = "e" * 64
    if not frozen_marker:
        del b.binding["source_notification_id"]  # Older prepared context; original durable request has it.
    legacy_event = {**b.source["events"][0], "event_id": "legacy-observation"}
    legacy = {"request_id": "legacy", "event_versions": {legacy_event["event_id"]: 4},
              "symbol": b.symbol, "queued_at": b.moment(4)}
    b.context["inputs"]["trigger_requests"] = [legacy, b.binding]
    b.context["source_event_versions"].update(legacy["event_versions"])
    b.seal("contexts", b.cid, b.context)
    with sqlite3.connect(b.store.data_root / "db/events.db") as db:
        db.execute("INSERT INTO event_versions VALUES(4,?,?)", (legacy_event["event_id"], json.dumps(legacy_event)))
    legacy_notice = b.box.enqueue("market:legacy", {"events": [legacy_event],
        "followup": {"symbols": [b.symbol], "event_ids": [legacy_event["event_id"]]}},
        category="market_opportunity", policy="opportunity", now=b.now - timedelta(minutes=6))
    with b.box.connection() as db:
        db.execute("UPDATE followups SET submitted=?,submitted_causes=?,status='queued' WHERE notification_id=?",
                    (json.dumps({b.symbol: "queued:legacy"}), json.dumps({b.symbol: legacy["event_versions"]}), legacy_notice))
    completion = {"decision_id": b.did, "context_id": b.cid, "completed_at": b.moment(1)}
    legacy_receipt = json.dumps({**legacy, **completion}) + "\n"
    b.ack.write_text(legacy_receipt)
    assert current_holder_notice(b.store, b.did, b.symbol, now=b.now) is None
    b.ack.write_text(legacy_receipt + json.dumps({**b.binding, **completion}) + "\n")
    assert current_holder_notice(b.store, b.did, b.symbol, now=b.now)["direction_trigger"]["notification_id"] == b.original


def test_legacy_sized_signal_waits_then_sends_when_receipt_arrives(bound_plan):
    b = _sized_action_fixture(bound_plan)
    ack = b.ack.read_text()
    b.ack.write_text("")
    ident = b.box.enqueue("legacy-sized-result", {"subject": "Qualified result", "plain": "Qualified result",
        "html": "Qualified result", "discord": "Qualified result", "decision_id": b.did,
        "decision_direction": "TRIM", "symbol": b.symbol}, category="committee_result", policy="decision", now=b.now)
    sent = []
    def send(channel, payload):
        sent.append(channel)
        return True
    b.box.flush(only_id=ident, now=b.now, sender=send)
    assert not sent
    assert all(item["last_error"] == "signal_review_receipt_pending" for item in b.box.receipt(ident)["channels"].values())
    b.ack.write_text(ack)
    b.box.flush(only_id=ident, now=b.now + timedelta(seconds=45), sender=send)
    assert sorted(sent) == ["discord", "email"]


def test_sealed_native_source_does_not_become_routine_when_queue_row_is_missing(bound):
    b = _sized_native_receipt(bound)
    b.binding["source_notification_id"] = b.original
    b.seal("contexts", b.cid, b.context)
    b.ack.write_text(json.dumps({**b.binding, "decision_id": b.did, "context_id": b.cid,
                                 "completed_at": b.moment(1)}) + "\n")
    b.ack.with_name("committees.jsonl").unlink()
    assert reconcile_decisions(b.store, b.box, now=b.now) == 0
    with b.box.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM notifications WHERE category='committee_result'").fetchone()[0] == 0


def test_durable_native_source_is_frozen_in_request_and_cannot_change_before_ack(tmp_path, monkeypatch):
    from openinvest.core.decision_evidence import prepare_context
    from openinvest.core.runner.event_format import EventBrief
    from openinvest.db.event_store import EventStore
    from openinvest.services.agent_queue import acknowledge_context_decision, bind_context_requests, enqueue_committee
    from tests.integrity_helpers import approve_event_reporting

    store = MemoryStore(tmp_path / "memory")
    index = EventStore(str(store.data_root / "db/events.db"))
    try:
        index.upsert_event({"event_id": "event", "one_line_claim": "Synthetic qualified event",
                            "stance": "risk", "severity": "high", "affected_symbols": ["TEST"],
                            "ts": datetime.now(timezone.utc).isoformat()})
        approve_event_reporting(index, "event")
        versions = {"event": index.get_event("event")["_version_id"]}
    finally:
        index.conn.close()
    cause, other = "a" * 64, "b" * 64
    enqueue_committee(["TEST"], ["event"], event_versions=versions, memory_root=store.root,
                      source_notification_id=cause)
    brief = EventBrief("Synthetic qualified event", versions)
    bindings = bind_context_requests(store.root, "TEST", brief, datetime.now(timezone.utc).isoformat())
    binding, = bindings
    assert binding["source_notification_id"] == cause
    context = prepare_context(store.root, "TEST", {"event_brief": brief, "trigger_requests": bindings})
    monkeypatch.setattr("openinvest.core.decision_evidence.current_decision", lambda *_a, **_kw: True)
    queue = store.root / ".agent_queue/committees.jsonl"
    original = queue.read_text()
    queue.write_text(original.replace(cause, other))
    assert acknowledge_context_decision(store.root, context["context_id"], "c" * 32) == 0
    queue.write_text(original)
    assert acknowledge_context_decision(store.root, context["context_id"], "c" * 32) == 1
    ack = json.loads((queue.parent / "committee_completions.jsonl").read_text())
    assert ack["source_notification_id"] == cause
