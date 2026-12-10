"""Decision journal writes bind feedback, reports and fills without conflating them."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from openinvest.core.decision_ledger import record_execution, record_feedback
from openinvest.core.memory_store import MemoryStore
from openinvest.db import trades_db


@pytest.fixture
def decisions():
    store = MemoryStore()
    days = ("2026-07-01", "2026-07-02")
    for day in days:
        directory = store.root / ".committee" / day
        directory.mkdir(parents=True)
        (directory / "AAPL.md").write_text("**Symbol**: AAPL\n**Verdict**: BUY (confidence 0.80)\n")
    return [f"{day}/AAPL" for day in days]


def test_feedback_retries_and_corrections_are_independent_of_execution(decisions):
    did, _ = decisions

    def submit(_):
        return record_feedback(did, "accepted", display_confirmed=True, idempotency_key="first")

    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(submit, range(8)))
    assert all(receipt == receipts[0] for receipt in receipts)
    assert receipts[0]["revision"] == 1
    assert receipts[0]["context_id"] is None
    assert "executed" not in receipts[0]
    correction = record_feedback(did, "deferred", reason="cost", idempotency_key="second")
    assert correction["revision"] == 2
    assert record_execution(did, False, reason="no cash")["revision"] == 1
    assert submit(None) == receipts[0]
    with pytest.raises(ValueError, match="idempotency_key"):
        record_feedback(did, "declined", idempotency_key="first")
    rows = (MemoryStore().root / ".dreams/executions.jsonl").read_text().splitlines()
    assert [(row["kind"], row["revision"]) for row in map(json.loads, rows)] == [
        ("feedback", 1), ("feedback", 2), ("execution", 1)]


@pytest.mark.parametrize("kwargs", [
    {"feedback_status": "maybe"}, {"feedback_status": "accepted", "reason": "typo"},
    {"feedback_status": "accepted", "context_id": "mismatched"},
    {"feedback_status": "accepted", "display_confirmed": "false"},
])
def test_invalid_feedback_never_appended(decisions, kwargs):
    with pytest.raises(ValueError):
        record_feedback(decisions[0], **kwargs)
    assert not (MemoryStore().root / ".dreams/executions.jsonl").exists()


def test_broken_journal_cannot_silently_lose_a_revision(decisions):
    path = MemoryStore().root / ".dreams/executions.jsonl"
    path.parent.mkdir()
    path.write_text('{"decision_id":')
    with pytest.raises(json.JSONDecodeError):
        record_feedback(decisions[0], "accepted")
    assert path.read_text() == '{"decision_id":'


def _history_fill(**overrides):
    from openinvest.jobs.ibkr_autopilot import _fill_evidence

    account = "fixture-account"
    mode = overrides.get("execution_domain", "broker_live").removeprefix("broker_")
    evidence = _fill_evidence({
        "account": account, "exec_id": "test-fill", "date": "2026-07-05",
        "sec_type": "STK", "side": "BOT", "qty": 2, "price": 100,
        "account_mode_evidence": {"account": account, "mode": mode, "source_reference": "fixture"},
    }, account)
    return {"action": "buy", "ts": "2026-07-05T12:00:00", "symbol": "AAPL",
            "units": 2, "price": 100, "source": "ibkr_autopilot", **evidence, **overrides}


@pytest.mark.parametrize(("overrides", "evidence", "executed"), [
    ({}, "broker_confirmed", True),
    ({"execution_domain": "broker_paper"}, "paper", None),
    ({"execution_domain": "broker_unknown"}, "ambiguous", None),
    ({"source": "mcp", "execution_domain": "client_reported", "evidence_basis": None}, "self_reported", True),
])
def test_link_to_observed_fill_retains_producer_evidence(decisions, overrides, evidence, executed):
    history = MemoryStore().root / "portfolio_history.jsonl"
    history.write_text(json.dumps(_history_fill(**overrides)) + "\n")

    def report(did):
        return record_execution(did, True, trade_ids=["history:0"], fill_status="partial")

    first = report(decisions[0])
    assert first["execution_evidence"] == evidence
    assert first["executed"] is executed
    assert first["fill_status"] == "partial"
    assert first["execution_domain"] == overrides.get("execution_domain", "broker_live")
    assert report(decisions[0]) == first
    with pytest.raises(ValueError, match="another decision"):
        report(decisions[1])


def test_sqlite_fill_requires_actual_matching_unclaimed_trade(decisions, monkeypatch, tmp_path):
    monkeypatch.setattr(trades_db, "DB_PATH", str(tmp_path / "trades.db"))
    db = trades_db.TradesDB()
    buy = db.record_trade("AAPL", "BUY", 2, 100)
    with pytest.raises(ValueError, match="no observed execution"):
        record_execution(decisions[0], True, trade_ids=[buy])
    db.patch_status(buy, "executed")
    assert record_execution(decisions[0], True, trade_ids=[buy])["execution_evidence"] == "self_reported"
    other = db.record_trade("AAPL", "BUY", 1, 100, verdict_id=decisions[1])
    sell = db.record_trade("AAPL", "SELL", 1, 100)
    for trade_id in (sell, other):
        db.patch_status(trade_id, "executed")
    for bad_ids in ([sell], [other], [999], [buy, buy], ["history:-1"], [True]):
        with pytest.raises(ValueError):
            record_execution(decisions[0], True, trade_ids=bad_ids)
    with pytest.raises(ValueError, match="positive"):
        record_execution(decisions[0], False, trade_ids=[buy])
    with pytest.raises(ValueError, match="linked broker fill"):
        record_execution(decisions[0], True, execution_domain="broker_live")


def test_trade_cannot_be_attributed_to_two_concurrent_decisions(decisions):
    (MemoryStore().root / "portfolio_history.jsonl").write_text(json.dumps(_history_fill()) + "\n")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(record_execution, did, True, trade_ids=["history:0"]) for did in decisions]
    assert sum(f.exception() is None for f in futures) == 1
    conflict, = [f.exception() for f in futures if f.exception()]
    assert isinstance(conflict, ValueError) and "another decision" in str(conflict)


def test_cited_broker_identity_survives_fee_updates_and_detects_replaced_fill(decisions, monkeypatch, tmp_path):
    from openinvest.core.decision_ledger import list_decisions

    monkeypatch.setattr(trades_db, "DB_PATH", str(tmp_path / "trades.db"))
    did = decisions[0]
    history = MemoryStore().root / "portfolio_history.jsonl"
    fill = _history_fill()
    receipt = fill["source_reference"]
    history.write_text(json.dumps(fill) + "\n")
    report = record_execution(did, True, trade_ids=["history:0"])
    assert report["trade_identities"].keys() == {"history:0"}

    receipt["commission"] = 0.35
    history.write_text(json.dumps(fill) + "\n")
    assert record_execution(did, True, trade_ids=["history:0"]) == report

    # A duplicated receipt in a restored/appended journal is still the same fill.
    history.write_text((json.dumps(fill) + "\n") * 2)
    with pytest.raises(ValueError, match="another decision"):
        record_execution(decisions[1], True, trade_ids=["history:1"])
    with pytest.raises(ValueError, match="duplicate fill"):
        record_execution(did, True, trade_ids=["history:0", "history:1"])

    def projected():
        return next(d for d in list_decisions(days=3650) if d["decision_id"] == did)

    assert projected()["execution_evidence"] == "broker_confirmed"
    receipt["exec_id"] = "another-order"
    history.write_text(json.dumps(fill) + "\n")
    view = projected()
    assert view["execution_evidence"] == "ambiguous" and view["executed"] is None
    assert not view["matched_trades"]


def test_old_day_key_replacement_has_its_own_feedback_revisions(decisions):
    did = decisions[0]
    first = record_feedback(did, "declined", idempotency_key="one")
    assert len(first["legacy_transcript_sha256"]) == 64
    transcript = MemoryStore().root / ".committee/2026-07-01/AAPL.md"
    transcript.write_text(transcript.read_text() + "\nUpdated CIO memo.\n")
    second = record_feedback(did, "accepted", idempotency_key="one")
    assert second["revision"] == 1
    assert first["legacy_transcript_sha256"] != second["legacy_transcript_sha256"]


@pytest.mark.parametrize(("domain", "field", "value"), [
    ("broker_live", "account", None),
    ("broker_live", "account", " "),
    ("broker_live", "account_mode", None),
    ("broker_live", "account_mode", "paper"),
    ("broker_paper", "account_mode", "live"),
    ("broker_live", "account_mode_evidence", {"account": "another-account", "mode": "live",
                                               "source_reference": "fixture"}),
])
def test_unbound_broker_account_is_ambiguous_on_write_and_read(decisions, monkeypatch, tmp_path, domain, field, value):
    from openinvest.core.decision_ledger import list_decisions

    monkeypatch.setattr(trades_db, "DB_PATH", str(tmp_path / "trades.db"))
    fill = _history_fill(execution_domain=domain)
    receipt = fill["source_reference"]
    if value is None:
        del receipt[field]
    else:
        receipt[field] = value
    (MemoryStore().root / "portfolio_history.jsonl").write_text(json.dumps(fill) + "\n")
    did = decisions[0]
    report = record_execution(did, True, trade_ids=["history:0"])
    assert report["execution_evidence"] == "ambiguous" and report["executed"] is None
    assert report["execution_domain"] == "broker_unknown"
    row = next(d for d in list_decisions(days=3650) if d["decision_id"] == did)
    assert row["execution_evidence"] == "ambiguous" and row["executed"] is None
    assert row["linked_trades"][0]["execution_domain"] == "broker_unknown"
    assert row["matched_trades"] == row["simulated_matched_trades"] == []
