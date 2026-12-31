"""Exercise the actual plan-receipt, verifier, release and channel gates in one ledger."""
from datetime import datetime, timedelta, timezone
import json
import re

import pytest
import requests

from openinvest.core import decision_evidence as evidence
from openinvest.core.committee.cio_parse import parse_cio_memo
from openinvest.core.committee.debate import CommitteeReport
from openinvest.core.committee.persist import _persist
from openinvest.core.committee.reasoning_quality import CHECKS, make_request, proposal_sources
from openinvest.core.config import set_config_override
from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.learning_control import ResearchJournal
from openinvest.core.memory_store import MemoryStore
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.core.runner.event_format import EventBrief
from openinvest.core.runner.loaders import load_committee_history, load_market_reference, load_position_facts
from openinvest.jobs.notification_delivery import current_holder_notice, reconcile_decisions
from openinvest.services import agent_queue
from openinvest.services.analysis_dispatch import dispatch_followups
from openinvest.services.holder_direction_release import _enabled_file, approved_release, identity
from openinvest.services.ledger_evidence import account_source_status
from openinvest.services.notification_outbox import NotificationOutbox
from openinvest.services.reasoning_review import review_once
from openinvest.services.review_plans import observe_native_bank_quote, plan_brief, update_plan
from tests.test_evaluation_protocol import protocol as legacy_protocol
from tests.test_evidence_eligibility import approve
from tests.test_native_bank_decision_input import SYMBOL, _tape, _write_current_quote, _write_tape
from tests.test_sized_advice_pending_risk import _enqueue_risk, _publish_risk, _record_action


def _stub_backend_transport(monkeypatch, *, lost_receipt=False):
    """Exercise the production request and decoding code through a synthetic HTTP transport."""
    def post(url, *, headers, json, timeout):
        assert url.endswith("/api/committee/run")
        assert json["symbols"] == [SYMBOL]
        assert isinstance(json["event_ids"], list)
        if lost_receipt:
            raise requests.Timeout("synthetic response lost after submission")
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"task_id": "dddddddddddd"}'
        return response

    monkeypatch.setattr(requests, "post", post)


def _publish_task_status(monkeypatch, directory, status):
    from openinvest.connectors import state_bus

    monkeypatch.setattr(state_bus, "_COMMITTEE_DIR", directory)
    state_bus.write_committee_status(status["task_id"], status)


def _synthetic_release_candidate(root, objective="growth"):
    """A synthetic isolated governance dossier for testing the real release gate."""
    release = {**identity(root, SYMBOL, objective), "author": "fixture-author"}
    protocol = {"schema": "openinvest.shadow_score.v1", "designation": "prospective",
                "instrument": SYMBOL, "candidate_id": "bank-notice-fixture",
                "model_version": release["model_version"], "version_sha256": {"code": release["code_sha256"]},
                "action_policy": {"objective": objective}, "frozen_at": "2025-01-28T00:00:00+00:00",
                "blocks": [["2025-02-01T00:00:00+00:00", "2025-04-30T00:00:00+00:00"]]}
    dataset = {"unit": "synthetic-notice-integration-fixture", "rows": 7}
    data_hash = digest(dataset)
    legacy = legacy_protocol()
    legacy["designation"] = "prospective_investment_evaluation"
    candidate = protocol["candidate_id"]
    ResearchJournal(root).register({"id": candidate, "shadow_protocol_sha256": digest(protocol)}, legacy)
    journal = root / "integrity"
    candidate_path = journal / "candidates" / (candidate + ".json")
    record = json.loads(candidate_path.read_text())
    record["registered_at"] = "2025-01-27T00:00:00+00:00"
    candidate_path.write_text(json.dumps(record))
    (journal / "final_set_uses.json").write_text(json.dumps({"datasets": {data_hash: candidate},
        "windows": [{"candidate": candidate, "start": legacy["final_start"], "end": legacy["final_end"]}]}))
    score = {"schema": "openinvest.shadow_score_result.v2", "designation": "prospective",
             "protocol_sha256": digest(protocol), "prediction": {"status": "passed"}, "action": {"status": "passed"},
             "learning_authorized": False, "publication_authorized": False, "execution_authorized": False}
    release.update(final_dataset_sha256=data_hash, protocol_sha256=digest(protocol), score_sha256=digest(score))
    reviews = [{"role": role, "reviewer": role + "-fixture", "release_sha256": digest(release),
                "conclusion": "passed", "open_blockers": []} for role in ("engineering", "data", "statistics")]
    parents = {"protocol:" + digest(protocol): protocol, "dataset:" + data_hash: dataset,
               "evaluation:" + digest(score): score, **{"review:" + digest(review): review for review in reviews}}
    for key, value in parents.items():
        approve(root, key, value)
    approve(root, "release:holder_notices:" + digest(release), release, parents=list(parents))
    return {"release": release, "protocol": protocol, "score": score, "reviews": reviews}


def test_web_result_stops_showing_sized_advice_at_taipei_close(tmp_path, monkeypatch, native_bank_session_clock):
    import asyncio

    from openinvest.connectors.web_api.routers import committee

    clock = native_bank_session_clock
    clock[0] = clock[0].replace(hour=11, minute=58)  # 19:58 Asia/Taipei, before the published close.
    store = MemoryStore(tmp_path / "memory")
    monkeypatch.setattr(committee, "MemoryStore", lambda: store)
    tasks = store.root / ".committee"
    monkeypatch.setattr(committee, "COMMITTEE_DIR", tasks)
    quote, _ = _write_current_quote(store, clock[0])
    context = evidence.prepare_context(store.root, SYMBOL, {"native_bank_quote": quote})
    sealed = _record_action(store, context, monkeypatch, direction="TRIM")
    did = sealed["decision_id"]
    records = store.root / ".evidence"
    decision = records / "decisions" / f"{did}.json"
    transcript = records / "transcripts" / f"{did}.md"
    original_evidence = decision.read_bytes(), transcript.read_bytes()
    proposal = json.loads(original_evidence[0])["payload"]["validated_proposal"]
    memo = "Synthetic sized TRIM memo"
    row = {"verdict": {**proposal, "decision_id": did}, "cio_memo": memo,
           "confidence_lookup": "Synthetic confidence", "debate_meta": {"text": "Synthetic CIO reasoning"}}
    archive = tasks / clock[0].date().isoformat() / f"{SYMBOL}.md"
    archive.parent.mkdir(parents=True)
    archive.write_text(f"# {memo}", encoding="utf-8")
    status = {"task_id": "synthetic", "status": "done", "phase": "done", "started_at": clock[0].isoformat(),
              "result": {"symbols": [SYMBOL], "by_asset": {SYMBOL: row}}}
    _publish_task_status(monkeypatch, store.root / ".committee", status)

    async def stream_result():
        response = await committee.committee_live("synthetic")
        async for frame in response.body_iterator:
            if frame.startswith("event: done\n"):
                return json.loads(frame.split("\ndata: ", 1)[1])["result"]["by_asset"][SYMBOL]
        pytest.fail("done event was not emitted")

    assert evidence.current_decision(store.root, sealed, SYMBOL, purpose="display")
    shown = committee.committee_status("synthetic").result["by_asset"][SYMBOL]
    assert shown["verdict"]["alloc_cny"] == -100
    assert memo in committee.committee_status_view("synthetic").body.decode()

    clock[0] = clock[0].replace(hour=12, minute=0)
    assert not evidence.current_decision(store.root, sealed, SYMBOL, purpose="display")
    shown = committee.committee_status("synthetic").result["by_asset"][SYMBOL]
    assert shown == asyncio.run(stream_result())
    assert shown["verdict"]["verdict"] == "UNCLEAR" and shown["verdict"]["alloc_cny"] == 0
    assert shown["verdict"]["trade_authorized"] is False
    assert shown["confidence_lookup"] is None and shown["debate_meta"] is None
    assert memo not in shown["cio_memo"]
    view = committee.committee_status_view("synthetic").body.decode()
    assert memo not in view and "¥-100" not in view
    assert (decision.read_bytes(), transcript.read_bytes()) == original_evidence
    assert row["verdict"]["alloc_cny"] == -100 and memo in archive.read_text(encoding="utf-8")


def _seal_plan_response(store, tmp_path, *, conditional_ask=False, wire_format="json", later_ask=None,
                        next_posting=False, cost_review=False, direction="ACCUMULATE", use_book_cost_basis=False,
                        dispatch_receipt_lost=False):
    """Stub transport replies only; parse, verify and persist a native plan response."""
    now = evidence.utc_now
    box = NotificationOutbox(store)
    dossier = _synthetic_release_candidate(tmp_path, "growth" if direction == "ACCUMULATE" else "protection")
    model = dossier["release"]["model_version"]
    assert model and model != "unknown"
    cutoff = now()
    _write_tape(store, _tape(cutoff))
    quote, quote_id = _write_current_quote(store, cutoff)
    successor = None
    if later_ask is not None:
        later_at = (cutoff + timedelta(microseconds=1)).isoformat()
        successor = {**quote, "ask": later_ask, "observed_at": later_at, "received_at": later_at}
        approve(store.data_root, "native_bank_quote:" + digest(successor), successor)
    if cost_review:
        from openinvest.services.bank_cost_opportunity import observe_bank_cost

        original = observe_bank_cost(store, SYMBOL, quote, now=now(), same_quote_review=lambda *_: False)
        assert original is not None
    else:
        original = _trigger_fixture_plan(store, model, cutoff, quote, wire_format, next_posting=next_posting)
    dispatch_followups(box, now=now(), only_id=original)
    [queued] = agent_queue._read("committees.jsonl", store.root)
    assert queued["source_notification_id"] == original
    with box.connection() as db:
        row = db.execute("SELECT status,task_id,submitted,reserved FROM followups WHERE notification_id=?",
                         (original,)).fetchone()
    if dispatch_receipt_lost:
        assert (row["status"], row["task_id"]) == ("unknown", None)
        assert json.loads(row["submitted"]) == {} and json.loads(row["reserved"]) == [SYMBOL]
    else:
        assert row["task_id"] == "d" * 12 and json.loads(row["submitted"]) == {SYMBOL: "queued:" + queued["id"]}

    frame = load_committee_history(SYMBOL, "2y", store, fetch=None, as_of=now())
    pm = PortfolioManager(store=store)
    ledger = account_source_status(pm)
    market = frame.attrs["native_bank_entry_brief"]
    current_price = float(frame["Close"].iloc[-1])
    position = load_position_facts(SYMBOL, pm, ledger, frame, current_price)
    assert position["quantity"]["status"] == "qualified" and position["quote"]["status"] == "unknown"
    reference = load_market_reference(SYMBOL, frame, current_price)
    brief = plan_brief(store, SYMBOL)
    events = EventBrief("", {})
    bindings = agent_queue.bind_context_requests(store.root, SYMBOL, events, now().isoformat(),
                                                 source_plan_bindings=brief.plan_bindings)
    assert [binding["request_id"] for binding in bindings] == [queued["id"]]
    facts = {"market_data": market, "event_brief": events, "source_plan_refs": brief.plan_refs,
             "source_plan_bindings": brief.plan_bindings, "trigger_requests": bindings,
             "portfolio_summary": str(brief), "position_facts": position, "market_reference": reference,
             "ledger_evidence": ledger, "native_bank_quote": quote,
             **{key: frame.attrs[key] for key in ("native_bank_tape_id", "native_bank_tape_valid_until")}}
    context = evidence.prepare_context(store.root, SYMBOL, facts, model=model)
    verdict = _review_and_persist_fixture_response(
        store, facts, context, model, conditional_ask=conditional_ask, wire_format=wire_format,
        direction=direction, cost_review=cost_review or use_book_cost_basis,
    )
    [ack] = agent_queue._read("committee_completions.jsonl", store.root)
    assert ack["request_id"] == queued["id"] and ack["context_id"] == context["context_id"]
    if cost_review:
        assert ack["bank_cost_review"] is True and ack["source_notification_id"] == original
    return box, dossier, verdict["decision_id"], quote_id, original, successor


def _trigger_fixture_plan(store, model, cutoff, quote, wire_format, *, next_posting):
    # Install the earlier plan from its own sealed context before observing the trigger.
    plan = {"conditions": [{"metric": "bank_bid", "op": ">=", "value": 730, "unit": "CNY/g"}],
            "logic": "all", "expires_at": (cutoff + timedelta(hours=1)).isoformat()}
    first_verdict = {"verdict": "HOLD", "decision_status": "READY", "review_plan": plan,
                     "reasoning_review": {"status": "passed"}}
    if next_posting:
        from openinvest.core.committee.scenarios import untyped_financial_statements

        plan.update(next_bank_posting=True, conditions=[], change_reason="Compare the first fresh posted sides.")
        memo = f"VERDICT: HOLD\nCONFIDENCE: 0.7\nREVIEW_PLAN_JSON: {json.dumps(plan)}"
        parsed = parse_cio_memo(memo) if wire_format == "text" else parse_cio_memo("", fields=first_verdict)
        first_verdict["_raw_proposal"] = parsed["_raw_proposal"]
        assert not untyped_financial_statements(memo, parsed["_raw_proposal"])
    old_context = evidence.prepare_context(store.root, SYMBOL, {"event_brief": ""}, model=model)
    old = evidence.record_decision(store.root, SYMBOL, {}, first_verdict, {}, context_id=old_context["context_id"])
    update_plan(store, SYMBOL, plan, evidence_id=old["decision_id"], now=cutoff - timedelta(seconds=3))
    if next_posting:
        from openinvest.services.event_trigger import reserve_analysis

        # The parent's earlier analysis already started the normal 12-hour cooldown.
        assert reserve_analysis(store, [(SYMBOL, 0)], now=cutoff - timedelta(minutes=1)) == [SYMBOL]
    triggered = observe_native_bank_quote(store, SYMBOL, quote, now=evidence.utc_now())
    assert triggered["state"] == "triggered"
    return triggered["notification_id"]

def _review_and_persist_fixture_response(store, facts, context, model, *, conditional_ask, wire_format,
                                         direction, cost_review):
    market = facts["market_data"]
    support = "Latest available bank bid 735.25000; bank ask 741.75000;"
    counter = "The next bid and ask are unknown."
    assert support in market and counter in market
    from tests.integrity_helpers import exit_alternatives
    memo = "Synthetic private debate marker. The observation supports adding exposure, subject to a future quote."
    fields = {"verdict": direction, "confidence": .6, "dominant_view": "quant",
              "suggested_alloc_cny": -1733 if direction == "TRIM" else 1733,
              "market_assessment": {"event": "terminal_return", "direction": "bullish", "horizon": "five sessions"},
              "alternatives": exit_alternatives(market="mixed", support="[positive]", counterevidence="[counter]"),
              "holder_direction": {"basis": "market_only_for_holder",
              "support_citation": "positive", "counter_citation": "counter"},
              "market_citations": [{"source_id": "market", "citation_id": name, "source_quote": text}
                                    for name, text in (("positive", support), ("counter", counter))]}
    if direction == "TRIM":
        fields["exit_intent"] = "risk_reduction"
    elif cost_review:
        fields["holder_direction"]["basis"] = "bank_entry_cost"
    if conditional_ask:
        from openinvest.core.holder_direction import ENTRY_QUOTE_CONDITION
        fields["holder_direction"]["entry_quote_condition"] = ENTRY_QUOTE_CONDITION
    if wire_format == "text":
        wire = "\n".join([
            "VERDICT: ACCUMULATE", "CONFIDENCE: 0.6", "DOMINANT_VIEW: quant", "SUGGESTED_ALLOC_CNY: 1733",
            *[f"{field.upper()}_JSON: {json.dumps(fields[field])}"
              for field in ("alternatives", "holder_direction", "market_citations", "market_assessment")],
            "", memo,
        ])
        verdict = parse_cio_memo(wire)
        memo = wire
    else:
        from openinvest.core.committee.cio_parse import strict_cio_json
        wire = json.dumps({**fields, "memo": memo})
        verdict = parse_cio_memo(memo, fields=strict_cio_json(wire))
    request = make_request(sources=proposal_sources({**facts, "context_id": context["context_id"]}, {}),
                           proposal={"fields": verdict["_raw_proposal"], "memo": memo, "wire": wire}, model=model)
    verifier_calls = []

    def ask(agent, text):
        packet = json.loads(text)
        verifier_calls.append(packet["request_sha256"])
        return json.dumps({"request_sha256": packet["request_sha256"], "checks": {key: "passed" for key in CHECKS}, "issues": []})

    review = review_once(request, memory_root=store.root, asset=SYMBOL, agent_factory=lambda *a, **kw: object(), ask=ask)
    assert verifier_calls == [request["request_sha256"]]
    assert review["status"] == "passed" and review["origin"] == "backend_api"
    verdict["reasoning_review"] = review
    report = CommitteeReport(asset={"symbol": SYMBOL}, cio_memo=memo, cio_model_memo=memo, market_data=market,
        macro_view="Synthetic macro evidence", risk_view="SIGNAL: ok\nMARKET_RISK: ordinary\nLIQUIDITY: available",
        position_facts=facts["position_facts"], market_reference=facts["market_reference"])
    meta = {"model": model, "converged": False, "final_round": 1, "max_rounds": 1}
    _persist(report, verdict, debate_meta=meta, input_health={"context_id": context["context_id"],
        "prepared_at": context["prepared_at"], "target_symbol": SYMBOL, "has_df": True,
        "ledger_evidence": facts["ledger_evidence"], "native_bank_quote": facts["native_bank_quote"]})
    proposed_id = verdict["decision_id"]
    assert verdict["alloc_cny"] == 0 and verdict["qualification_reason"] == "account_execution_only"
    assert evidence.current_decision(store.root, {"decision_id": proposed_id}, SYMBOL, purpose="display")
    return verdict



@pytest.mark.parametrize(("latest_ask", "approved", "eligible"), [
    pytest.param(760.00, True, False, id="above-book"),
    pytest.param(759.93, True, False, id="equal-book"),
    pytest.param(745.00, True, True, id="higher-but-still-below-book"),
    pytest.param(741.75, True, True, id="same-posted-ask"),
    pytest.param(760.00, False, True, id="unapproved-price-cannot-invalidate"),
])
def test_next_posting_book_cost_direction_rechecks_new_approved_ask(
        tmp_path, monkeypatch, native_bank_session_clock, latest_ask, approved, eligible):
    from openinvest.services.review_plans import load_approved_native_bank_quote

    # This ordinary plan receipt has no private cost request freshness guard.
    monkeypatch.delenv("INVEST_TEST_ISOLATED")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    _stub_backend_transport(monkeypatch)
    monkeypatch.setenv("LLM_MODEL", "synthetic-backend-sol")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    store = MemoryStore()
    set_config_override({"event": {"enabled": True, "email_mode": "daily_and_signals"}})
    store.write("user", "user", {}, "Synthetic owner")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL}]}, "")
    store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "cash": {"CNY": 10000},
        "holdings": [{"symbol": SYMBOL, "native_instrument": SYMBOL, "yfinance_proxy": SYMBOL,
                      "kind": "metal", "proxy_kind": "direct", "unit_label": "克", "cost_currency": "CNY",
                      "avg_cost": 759.93, "units": 79}]}, "")
    _, dossier, decision_id, _, notification_id, successor = _seal_plan_response(
        store, tmp_path, next_posting=True, use_book_cost_basis=True, later_ask=latest_ask if approved else None)
    release = _enabled_file(tmp_path, SYMBOL, "growth")
    release.parent.mkdir(exist_ok=True)
    release.write_text(json.dumps(dossier))
    clock = native_bank_session_clock
    previous_notice = current_holder_notice(store, decision_id, SYMBOL, now=clock[0])
    assert previous_notice["direction_trigger"]["category"] == "plan_review"
    assert previous_notice["direction_trigger"]["notification_id"] == notification_id
    assert "低于已核均价" in previous_notice["plain"]
    assert "首个可用银行卖出价须不高于" not in previous_notice["plain"]

    posting = store.data_root / "integrity/native-bank-quote.json"
    if successor is None:
        observed = (clock[0] + timedelta(minutes=1)).isoformat()
        successor = {**json.loads(posting.read_text()), "ask": latest_ask,
                     "observed_at": observed, "received_at": observed}
    clock[0] = datetime.fromisoformat(successor["received_at"])
    posting.write_text(json.dumps(successor))
    if approved:
        assert load_approved_native_bank_quote(store, SYMBOL, now=clock[0]) == successor
    else:
        with pytest.raises(ValueError, match="native_bank_quote_approval_missing"):
            load_approved_native_bank_quote(store, SYMBOL, now=clock[0])
    decision = {"decision_id": decision_id}
    assert evidence.current_decision(store.root, decision, SYMBOL, purpose="prior_context")
    assert evidence.current_decision(store.root, decision, SYMBOL, purpose="completion")
    assert not evidence.current_decision(store.root, decision, SYMBOL, purpose="execution")
    assert evidence.current_decision(store.root, decision, SYMBOL, purpose="display") is eligible
    assert bool(current_holder_notice(store, decision_id, SYMBOL, now=clock[0])) is eligible


@pytest.mark.parametrize(("direction", "interruption"), [
    ("ACCUMULATE", None), ("TRIM", None), ("ACCUMULATE", "quote_revoked"),
    ("ACCUMULATE", "source_changed"), ("ACCUMULATE", "expired"),
    ("ACCUMULATE", "no_opt_in"), ("ACCUMULATE", "different_owner"),
    ("ACCUMULATE", "lost_receipt"), ("ACCUMULATE", "lost_reservation"),
    ("ACCUMULATE", "lost_request_source"),
])
def test_private_cost_result_requires_exact_completion_and_current_owner_release(
        tmp_path, monkeypatch, direction, interruption, native_bank_session_clock):
    from openinvest.jobs.notification_delivery import _completed_signal_trigger

    # Use the real approval and evidence validators in the OS-isolated fixture.
    monkeypatch.delenv("INVEST_TEST_ISOLATED")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setenv("LLM_MODEL", "synthetic-backend-sol")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    receipt_lost = interruption in ("lost_receipt", "lost_reservation", "lost_request_source")
    _stub_backend_transport(monkeypatch, lost_receipt=receipt_lost)
    store = MemoryStore()
    set_config_override({"event": {"enabled": True,
        "email_mode": "daily_only" if interruption == "no_opt_in" else "daily_and_signals"}})
    store.write("user", "user", {}, "Synthetic owner")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL}]}, "")
    store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "cash": {"CNY": 10000},
        "holdings": [{"symbol": SYMBOL, "native_instrument": SYMBOL, "yfinance_proxy": SYMBOL,
                      "kind": "metal", "proxy_kind": "direct", "unit_label": "克", "cost_currency": "CNY",
                      "avg_cost": 759.93, "units": 79}]}, "")
    box, dossier, did, quote_id, source_id, _ = _seal_plan_response(
        store, tmp_path, cost_review=True, direction=direction, dispatch_receipt_lost=receipt_lost)
    clock = native_bank_session_clock
    now = clock[0]
    assert current_holder_notice(store, did, SYMBOL, now=now) is None  # Default remains shadow.
    decision = json.loads((store.root / ".evidence/decisions" / (did + ".json")).read_text())["payload"]
    assert _completed_signal_trigger(store, decision, now) is None  # Never a generic order or HOLD cause.
    activation = _enabled_file(tmp_path, SYMBOL, "growth" if direction == "ACCUMULATE" else "protection")
    activation.parent.mkdir(parents=True)
    activation.write_text(json.dumps(dossier))
    model = dossier["release"]["model_version"]
    assert approved_release(tmp_path, SYMBOL, direction, model) == digest(dossier["release"])
    if interruption == "different_owner":
        monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path / "another_owner")
    if interruption == "lost_reservation":
        with box.connection() as db:
            db.execute("UPDATE followups SET reserved='[]' WHERE notification_id=?", (source_id,))
    if interruption == "lost_request_source":
        queue = store.root / ".agent_queue/committees.jsonl"
        [request] = agent_queue._read("committees.jsonl", store.root)
        queue.write_text(json.dumps({**request, "source_notification_id": "0" * 64}) + "\n")
    if interruption in ("different_owner", "no_opt_in", "lost_reservation", "lost_request_source"):
        assert current_holder_notice(store, did, SYMBOL, now=now) is None
        assert reconcile_decisions(store, box, now=now) == 0
        return

    ready = current_holder_notice(store, did, SYMBOL, now=now)
    assert ready["direction_only"] and ready["decision_direction"] == direction
    source = ready["direction_trigger"]
    assert source["category"] == "bank_entry_cost_review" and source["notification_id"] == source_id
    assert set(source) == {"category", "notification_id", "request_id", "valid_until"}
    # A valid digest can contain the digit sequence 1733. Keep checking every
    # channel and metadata field for the private amount, excluding only opaque IDs.
    outgoing = re.sub(
        r'"(?:decision_id|context_id|notification_id|request_id|holder_release)": "[0-9a-f-]{24,64}"',
        '""', json.dumps(ready, ensure_ascii=False),
    )
    assert "759.93" not in outgoing and "1733" not in outgoing and "Synthetic private debate marker" not in outgoing
    assert not evidence.current_decision(store.root, {"decision_id": did}, SYMBOL, purpose="execution")

    reconcile_decisions(store, box, now=now)
    reconcile_decisions(store, box, now=now)
    with box.connection() as db:
        result, = db.execute("SELECT id,policy,expires FROM notifications WHERE category='committee_result'")
    assert result["policy"] == "opportunity" and result["expires"] == pytest.approx(source["valid_until"], abs=1e-5)
    assert all(r["status"] == "disabled" for r in box.receipt(source_id)["channels"].values())

    if interruption == "quote_revoked":
        Eligibility(store.data_root).revoke(quote_id, "Synthetic capture withdrawn")
    elif interruption == "source_changed":
        with box.connection() as db:
            db.execute("UPDATE followups SET submitted='{}' WHERE notification_id=?", (source_id,))
    elif interruption == "expired":
        clock[0] = datetime.fromtimestamp(source["valid_until"], timezone.utc)
    sent = []

    def capture(channel, payload):
        sent.append((channel, payload))
        return "mock accepted"

    box.flush(now=clock[0], only_id=result["id"], sender=capture)
    box.flush(now=clock[0], only_id=result["id"], sender=capture)
    if interruption in (None, "lost_receipt"):
        assert [channel for channel, _ in sent] == ["discord", "email"]
        assert all(payload["plain"] == ready["plain"] and payload.get("direction_only") for _, payload in sent)
    else:
        assert not sent
        assert all(row["status"] in ("suppressed", "expired")
                   for row in box.receipt(result["id"])["channels"].values())
        with box.connection() as db:
            assert db.execute("SELECT count(*) FROM notifications WHERE category='decision_quality'").fetchone()[0] == 0


@pytest.mark.parametrize(("interruption", "conditional_ask", "wire_format", "next_posting"), [
    ("quote_revoked", False, "json", False), ("qualified_risk", False, "json", False),
    ("quote_revoked", True, "json", False), ("higher_ask", True, "text", False),
    ("lower_ask", True, "json", False), ("lower_ask", True, "text", True), ("quote_revoked", True, "json", True),
])
def test_actual_native_plan_direction_notice_respects_release_and_remains_idempotent(
        tmp_path, monkeypatch, interruption, conditional_ask, wire_format, next_posting, native_bank_session_clock):
    # Prospective-shaped records exist solely under the isolated test root.
    monkeypatch.delenv("INVEST_TEST_ISOLATED")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setenv("LLM_MODEL", "synthetic-backend-sol")
    monkeypatch.setenv("INVEST_REASONING_BY", "backend")
    _stub_backend_transport(monkeypatch)
    store = MemoryStore()
    book_cost = 735.99
    set_config_override({"event": {"enabled": True, "email_mode": "daily_and_signals"}})
    store.write("user", "user", {}, "Synthetic owner")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": SYMBOL}]}, "")
    store.write("portfolio", "portfolio", {"ledger_domain": "client_reported", "cash": {"CNY": 10000},
        "holdings": [{"symbol": SYMBOL, "native_instrument": SYMBOL, "yfinance_proxy": SYMBOL,
                      "kind": "metal", "proxy_kind": "direct", "unit_label": "克", "cost_currency": "CNY",
                      "avg_cost": book_cost, "units": 79}]}, "")
    risk = None
    if interruption == "qualified_risk":
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr("tests.test_sized_advice_pending_risk.datetime", datetime)
            risk = _publish_risk(store)
    later_ask = {"higher_ask": 745, "lower_ask": 741}.get(interruption)
    box, dossier, did, quote_id, original, successor = _seal_plan_response(
        store, tmp_path, conditional_ask=conditional_ask, wire_format=wire_format, later_ask=later_ask,
        next_posting=next_posting,
    )
    now = evidence.utc_now
    assert current_holder_notice(store, did, SYMBOL, now=now()) is None
    assert reconcile_decisions(store, box, now=now()) == 0

    release = _enabled_file(tmp_path, SYMBOL, "growth")
    release.parent.mkdir(exist_ok=True)
    release.write_text(json.dumps(dossier))
    assert approved_release(tmp_path, SYMBOL, "ACCUMULATE", dossier["release"]["model_version"]) == digest(dossier["release"])
    for _ in range(2):
        reconcile_decisions(store, box, now=now())
    with box.connection() as db:
        [row] = db.execute("SELECT id,payload FROM notifications WHERE category='committee_result'").fetchall()
    payload = json.loads(row["payload"])
    assert payload["direction_only"] and payload["decision_direction"] == "ACCUMULATE"
    assert payload["direction_trigger"]["notification_id"] == original
    posting = json.loads((store.data_root / "integrity/native-bank-quote.json").read_text())
    assert posting["ask"] > book_cost  # Trend addition does not require averaging down.
    clock = datetime.fromisoformat(posting["observed_at"]).astimezone(timezone(timedelta(hours=8)))
    assert "计划复核完成" in payload["plain"] and "机会计划" in payload["plain"]
    assert clock.strftime("%Y-%m-%d %H:%M:%S UTC+8") in payload["plain"]
    assert "735.25000" in payload["plain"]
    assert ("首个可用银行卖出价须不高于 ¥741.75/克" in payload["plain"]) is conditional_ask
    assert not any(needle in payload[key] for key in ("plain", "html", "discord")
                   for needle in ("1733", str(book_cost), "730", "Synthetic private debate marker"))
    if conditional_ask:
        from openinvest.connectors.web_api.routers import committee

        decision = json.loads((store.root / ".evidence/decisions" / (did + ".json")).read_text())["payload"]
        original_row = {"verdict": {**decision["validated_proposal"], "decision_id": did},
                        "cio_memo": "Synthetic private debate marker", "debate_meta": {"text": "private debate"}}
        status = {"task_id": "synthetic", "status": "done", "started_at": now().isoformat(),
                  "result": {"symbols": [SYMBOL], "by_asset": {SYMBOL: original_row}}}
        _publish_task_status(monkeypatch, store.root / ".committee", status)
        shown = committee.committee_status("synthetic").result["by_asset"][SYMBOL]
        assert shown["verdict"]["holder_direction_display"]["entry_quote_condition"]["ask"] == 741.75
        assert not shown["verdict"]["trade_authorized"]
        assert "_raw_proposal" not in shown["verdict"]
        assert shown["debate_meta"] is None
        view = committee.committee_status_view("synthetic").body.decode()
        assert "¥741.75/克" in view and "Synthetic private debate marker" not in view
        assert original_row["verdict"]["_raw_proposal"]["alloc_cny"] == 1733
    sent = []

    def deliver(channel, body):
        sent.append((channel, body["plain"]))
        if channel == "discord":
            if successor is not None:
                native_bank_session_clock[0] = datetime.fromisoformat(successor["received_at"])
                (store.data_root / "integrity/native-bank-quote.json").write_text(json.dumps(successor))
            elif risk is None:
                Eligibility(tmp_path).revoke(quote_id, "withdrawn synthetic posting")
            else:
                _enqueue_risk(box, risk, now=now())
                assert not agent_queue.pending_committee_items(memory_root=store.root)
            return True
        return True

    # Every channel independently rechecks the current source at send time.
    box.flush(only_id=row["id"], now=now(), sender=deliver)
    expected = ["discord", "email"] if interruption == "lower_ask" else ["discord"]
    assert [channel for channel, _ in sent] == expected
    box.flush(only_id=row["id"], now=now(), sender=deliver)
    assert len(sent) == len(expected)
    assert bool(current_holder_notice(store, did, SYMBOL, now=now())) == (interruption == "lower_ask")
    if conditional_ask:
        shown = committee.committee_status("synthetic").result["by_asset"][SYMBOL]
        view = committee.committee_status_view("synthetic").body.decode()
        if interruption == "lower_ask":
            assert shown["verdict"]["verdict"] == "ACCUMULATE" and "¥741.75/克" in view
        else:
            assert shown["verdict"]["verdict"] == "UNCLEAR" and "¥741.75/克" not in view
