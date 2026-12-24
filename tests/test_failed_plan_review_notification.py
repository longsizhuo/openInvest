"""Only an exact, confirmed backend failure can produce a plan quality notice."""
from datetime import timedelta
import json

import pytest

from openinvest.connectors import state_bus
from openinvest.core.config import set_config_override
from openinvest.core.decision_evidence import _write_once
from openinvest.core.evidence_eligibility import Eligibility
from openinvest.core.memory_store import MemoryStore, append_jsonl
from openinvest.jobs.notification_delivery import reconcile_plan_failures
from openinvest.services import agent_queue
from openinvest.services.analysis_dispatch import dispatch_followups
from openinvest.services.notification_outbox import NotificationOutbox
from openinvest.services.review_plans import observe_native_bank_quote
from tests.test_native_bank_decision_input import SYMBOL, _write_current_quote
from tests.test_review_plans_quality import NOW, _bound_family_plan, plan


@pytest.fixture
def failed_plan(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", store.root)
    monkeypatch.setattr(state_bus, "_COMMITTEE_DIR", store.root / ".committee")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    task_id = "a" * 12
    monkeypatch.setattr("openinvest.services.event_trigger._trigger_committee", lambda **kw: task_id)
    set_config_override({"event": {"enabled": True}})
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL}]}, "")
    trigger_at = NOW + timedelta(days=1)
    queued_at = trigger_at + timedelta(seconds=5, microseconds=500000)
    monkeypatch.setattr(agent_queue, "_now", lambda: queued_at)
    config = plan(730)
    config["conditions"][0].update(unit="CNY/g", metric="bank_bid")
    _bound_family_plan(store, config, {"event_brief": ""}, symbol=SYMBOL)
    quote, quote_id = _write_current_quote(store, trigger_at)
    original = observe_native_bank_quote(store, SYMBOL, quote, now=trigger_at)["notification_id"]
    outbox = NotificationOutbox(store)
    dispatch_followups(outbox, now=queued_at, only_id=original)
    [request] = agent_queue._read("committees.jsonl", store.root)
    assert request["source_notification_id"] == original
    ended = queued_at + timedelta(seconds=2)
    state = {"task_id": task_id, "symbols": [SYMBOL], "status": "error", "phase": "error",
             "started_at": queued_at.isoformat(timespec="seconds"),
             "running_at": queued_at.isoformat(timespec="seconds"),
             "ended_at": ended.isoformat(timespec="seconds"), "error": "private trace and costs"}
    state_bus.write_committee_status(task_id, state)
    return store, outbox, original, request, state, quote_id, ended + timedelta(seconds=1)


def test_known_failure_queues_only_one_redacted_notice_and_does_not_ack(failed_plan):
    store, outbox, original, request, state, _, now = failed_plan
    for _ in range(2):
        reconcile_plan_failures(store, outbox, now=now)
    with outbox.connection() as db:
        [row] = db.execute("SELECT id,expires,payload FROM notifications WHERE category='decision_quality'").fetchall()
    body = json.loads(row["payload"])
    assert row["expires"] == request["valid_until"]
    assert body["plan_review_failure"]["task_id"] == state["task_id"]
    assert body["plan_review_failure"]["source_notification_id"] == original
    assert body["decision_quality"] and "执行失败" in body["plain"]
    assert not any("private trace" in body[name] for name in ("plain", "discord", "html"))
    emitted = []
    outbox.flush(only_id=row["id"], now=now, sender=lambda channel, payload: not emitted.append(channel))
    assert set(emitted) == {"email", "discord"}
    assert agent_queue._read("committee_completions.jsonl", store.root) == []


@pytest.mark.parametrize("case", ["unknown_http", "agent_request", "running", "done_without_completion",
                                   "missing_status", "other_symbol", "expired", "other_cause"])
def test_only_exact_terminal_failure_notifies(failed_plan, case):
    store, outbox, original, request, state, _, now = failed_plan
    if case in ("unknown_http", "agent_request"):
        with outbox.connection() as db:
            db.execute("UPDATE followups SET status=?,task_id=? WHERE notification_id=?",
                       ("unknown" if case == "unknown_http" else "queued",
                        None if case == "unknown_http" else "queued:" + request["id"], original))
    elif case in ("running", "done_without_completion", "other_symbol"):
        if case == "other_symbol":
            state["symbols"] = ["SYNTHETIC"]
        else:
            state["status"] = state["phase"] = "running" if case == "running" else "done"
        state_bus.write_committee_status(state["task_id"], state)
    elif case == "missing_status":
        (store.root / ".committee" / state["task_id"] / "status.json").unlink()
    elif case == "expired":
        now += timedelta(days=2)
    else:
        request["source_notification_id"] = "b" * 64
        (store.root / ".agent_queue/committees.jsonl").write_text(json.dumps(request) + "\n")
    assert reconcile_plan_failures(store, outbox, now=now) == 0


@pytest.mark.parametrize("superseded_by", ["revocation", "sealed_verifier_draft", "completion"])
def test_each_channel_revalidates_failure_before_sending(failed_plan, superseded_by):
    store, outbox, original, request, _, quote_id, now = failed_plan
    assert reconcile_plan_failures(store, outbox, now=now) == 1
    with outbox.connection() as db:
        [notice] = db.execute("SELECT id FROM notifications WHERE category='decision_quality'").fetchall()
    cid = "c" * 32
    evidence = store.root / ".evidence"
    binding = {"request_id": request["id"], "symbol": SYMBOL, "source_notification_id": original,
               "queued_at": request["queued_at"], "plan_source": request["plan_source"]}
    sent = []

    def sender(channel, payload):
        sent.append(channel)
        if superseded_by == "revocation":
            Eligibility(store.data_root).revoke(quote_id, "withdrawn synthetic observation")
        elif superseded_by == "sealed_verifier_draft":
            _write_once(evidence / "contexts" / f"{cid}.json", {
                "context_id": cid, "symbol": SYMBOL, "inputs": {"trigger_requests": [binding]}})
            _write_once(evidence / "reasoning/drafts" / ("d" * 64 + ".json"), {
                "request": {"sources": {"analysis_context": {"value": cid}}}})
        else:
            append_jsonl(store.root / ".agent_queue/committee_completions.jsonl", binding)
        return True

    outbox.flush(only_id=notice["id"], now=now, sender=sender)
    assert len(sent) == 1
    assert sorted(c["status"] for c in outbox.receipt(notice["id"])["channels"].values()) == ["accepted", "suppressed"]
    assert reconcile_plan_failures(store, outbox, now=now) == 0
