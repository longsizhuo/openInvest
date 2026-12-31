"""Exercise durable plan and decision checks with real files and SQLite."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from openinvest.core import decision_evidence
from openinvest.core.memory_store import MemoryStore
from openinvest.core.evidence_eligibility import EvidenceIntegrityError, EvidenceUnavailable, digest
from openinvest.services.notification_outbox import NotificationOutbox
from openinvest.services.review_plans import (
    _key,
    observe_quote,
    plan_notice_current,
    plan_qualification,
    update_plan,
)


def test_outbox_schema_failure_reaches_pending_risk_check(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    context = {"inputs": {}}
    assert decision_evidence._pending_risk_status(store.root, "SYNTHETIC", context) == "clear"
    box = NotificationOutbox(store)
    with box.connection() as db:
        db.execute("DROP TABLE followups")
    with pytest.raises(sqlite3.OperationalError, match="followups"):
        decision_evidence._pending_risk_status(store.root, "SYNTHETIC", context)


def test_missing_decision_and_corrupt_sealed_json_have_distinct_outcomes(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    ident = "a" * 32
    health = {"decision_id": ident}
    assert not decision_evidence.current_decision(store.root, health, "SYNTHETIC")
    path = store.root / ".evidence/decisions" / f"{ident}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")
    with pytest.raises(EvidenceIntegrityError, match="invalid sealed evidence encoding"):
        decision_evidence.current_decision(store.root, health, "SYNTHETIC")
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(EvidenceIntegrityError, match="invalid sealed evidence envelope"):
        decision_evidence.current_decision(store.root, health, "SYNTHETIC")

    path.write_text(json.dumps({"payload": {}, "sha256": "1" * 64}), encoding="utf-8")
    with pytest.raises(EvidenceIntegrityError, match="integrity check failed"):
        decision_evidence.current_decision(store.root, health, "SYNTHETIC")
    path.write_text(json.dumps({"payload": {}, "sha256": digest({})}), encoding="utf-8")
    with pytest.raises(EvidenceIntegrityError, match="identity mismatch"):
        decision_evidence.current_decision(store.root, health, "SYNTHETIC")
    payload = {"decision_id": ident}
    path.write_text(json.dumps({"payload": payload, "sha256": digest(payload)}), encoding="utf-8")
    with pytest.raises(KeyError, match="symbol"):
        decision_evidence.current_decision(store.root, health, "SYNTHETIC")


def test_real_plan_notice_rechecks_durable_evidence_without_masking_io_failure(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    symbol = "SYNTHETIC"
    now = datetime.now(timezone.utc)
    spec = {
        "conditions": [{"metric": "quote_price", "unit": "USD/unit", "op": ">=", "value": 100}],
        "logic": "all",
        "expires_at": (now + timedelta(days=1)).isoformat(),
    }
    context = decision_evidence.prepare_context(store.root, symbol, {})
    proposal = {
        "verdict": "HOLD",
        "decision_status": "READY",
        "reasoning_review": {"status": "passed"},
        "review_plan": spec,
    }
    parent = decision_evidence.record_decision(store.root, symbol, {}, proposal, {}, context_id=context["context_id"])
    plan = update_plan(store, symbol, spec, evidence_id=parent["decision_id"], now=now)
    assert plan_qualification(store, symbol, plan)["allowed"]
    trigger = observe_quote(store, symbol, 101, now=now + timedelta(seconds=5))
    assert trigger["state"] == "triggered"
    with NotificationOutbox(store).connection() as db:
        payload = json.loads(
            db.execute("SELECT payload FROM notifications WHERE id=?", (trigger["notification_id"],)).fetchone()[0]
        )
    assert plan_notice_current(store, payload)
    seal = store.root / ".evidence/review_plans" / f"{plan['plan_id']}.json"
    original = seal.read_bytes()
    damaged = json.loads(original)
    damaged["payload"]["change_reason"] = "altered on disk"
    seal.write_text(json.dumps(damaged), encoding="utf-8")
    with pytest.raises(EvidenceIntegrityError, match="integrity check failed"):
        plan_notice_current(store, payload)
    seal.write_bytes(original)
    assert plan_notice_current(store, payload)
    path = store.root / ".state" / f"{_key(symbol, 'review')}.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        plan_notice_current(store, payload)
    path.unlink()
    assert not plan_notice_current(store, payload)


@pytest.mark.parametrize(
    ("expiry", "error"),
    [
        (None, EvidenceUnavailable),
        (1, EvidenceIntegrityError),
        ("bad date", EvidenceIntegrityError),
        ("2025-01-01T00:00:00", EvidenceIntegrityError),
        ("2025-01-01T00:00:00+00:00", EvidenceUnavailable),
    ],
)
def test_sealed_context_distinguishes_legacy_missing_tape_expiry_from_corrupt_timestamp(tmp_path, expiry, error):
    store = MemoryStore(tmp_path / "memory")
    context = decision_evidence.prepare_context(store.root, "BOT-CNY-GOLD", {})
    path = store.root / ".evidence/contexts" / (context["context_id"] + ".json")
    sealed = json.loads(path.read_bytes())
    sealed["payload"]["inputs"]["native_bank_tape_id"] = "native_bank_tape:" + "0" * 64
    if expiry is not None:
        sealed["payload"]["inputs"]["native_bank_tape_valid_until"] = expiry
    sealed["sha256"] = digest(sealed["payload"])
    path.write_text(json.dumps(sealed), encoding="utf-8")
    with pytest.raises(error):
        decision_evidence.load_context(store.root, context["context_id"], "BOT-CNY-GOLD")
