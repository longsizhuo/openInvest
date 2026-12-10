"""Exercise notification failures on real evidence files, SQLite transactions and channel leases."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from openinvest.core.evidence_eligibility import EvidenceIntegrityError, digest
from openinvest.core.memory_store import MemoryStore
from openinvest.db.event_store import EventStore
from openinvest.jobs.notification_delivery import current_plan_failure_notice, reconcile_decisions, verified_signal_action
from openinvest.services.notification_outbox import NotificationOutbox, decision_quality_payload


def test_missing_decision_is_distinct_from_a_broken_internal_record(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    decision_id = "a" * 32
    assert verified_signal_action(store, decision_id, "SYNTH") == (False, None)
    folder = store.root / ".evidence" / "decisions"
    folder.mkdir(parents=True)
    path = folder / (decision_id + ".json")
    path.write_text('{"payload":{}}')
    with pytest.raises(EvidenceIntegrityError):
        verified_signal_action(store, decision_id, "SYNTH")
    path.write_text("{")
    with pytest.raises(EvidenceIntegrityError):
        verified_signal_action(store, decision_id, "SYNTH")


@pytest.mark.parametrize("corruption", ["decision_digest", "decision_id", "transcript_digest"])
def test_reconciliation_reports_broken_committed_seals(tmp_path, corruption):
    store = MemoryStore(tmp_path / "memory")
    box = NotificationOutbox(store)
    now = datetime.now(timezone.utc)
    decision_id = "a" * 32
    root = store.root / ".evidence"
    decisions, transcripts = root / "decisions", root / "transcripts"
    decisions.mkdir(parents=True)
    transcripts.mkdir()
    name = decision_id + ".json"
    payload = {"origin": "prospective", "decision_id": decision_id, "recorded_at": now.isoformat()}
    record = {"payload": payload, "sha256": digest(payload)}
    (decisions / name).write_text(json.dumps(record))
    # A writer can be between committing the decision and sealing its transcript.
    assert reconcile_decisions(store, box, now=now) == 0
    assert store.state_get("notification_reconcile_errors") is None

    if corruption == "transcript_digest":
        (transcripts / name).write_text(json.dumps({"payload": {"text": "altered"}, "sha256": "0" * 64}))
    else:
        if corruption == "decision_id":
            payload["decision_id"] = "b" * 32
            record["sha256"] = digest(payload)
        else:
            record["sha256"] = "0" * 64
        (decisions / name).write_text(json.dumps(record))
        with pytest.raises(EvidenceIntegrityError):
            verified_signal_action(store, decision_id, "SYNTH")
        with pytest.raises(EvidenceIntegrityError):
            decision_quality_payload({"symbol": "SYNTH", "decision_id": decision_id}, store=store)
    with pytest.raises(EvidenceIntegrityError):
        reconcile_decisions(store, box, now=now)
    assert store.state_get("notification_reconcile_errors") == {name: "EvidenceIntegrityError"}
    assert box.status_counts() == {}


def test_unreadable_plan_outbox_is_distinct_from_no_confirmed_failure(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    box = NotificationOutbox(store)
    now = datetime.now(timezone.utc)
    ident = "a" * 64
    assert current_plan_failure_notice(store, ident, now=now) is None
    with box.connection() as db:
        db.execute("ALTER TABLE followups RENAME TO damaged_followups")
    with pytest.raises(sqlite3.OperationalError, match="followups"):
        current_plan_failure_notice(store, ident, now=now)


def test_preflight_database_failure_never_sends_and_is_retryable_after_repair(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    box = NotificationOutbox(store)
    now = datetime(2026, 11, 8, tzinfo=timezone.utc)
    payload = {
        "subject": "alert",
        "plain": "private-original",
        "discord": "private-original",
        "html": "private-original",
        "events": [{"event_id": "missing", "_version_id": 1}],
        "opportunity_review": True,
        "account_snapshot_included": False,
    }
    ident = box.enqueue("bound-event", payload, category="market_opportunity", policy="decision", now=now)
    path = store.data_root / "db" / "events.db"
    path.write_bytes(b"this is not a SQLite database")
    sent = []

    def sender(channel, body):
        sent.append((channel, body["plain"]))
        return True

    with pytest.raises(sqlite3.DatabaseError):
        box.flush(only_id=ident, now=now, sender=sender)
    assert not sent
    assert box.receipt(ident)["channels"]["discord"]["status"] == "preparing"

    path.unlink()
    EventStore(str(path)).conn.close()
    now += timedelta(minutes=6)
    box.flush(now=now, sender=sender)
    assert not sent
    assert {r["status"] for r in box.receipt(ident)["channels"].values()} == {"suppressed"}
    for _ in range(2):
        box.flush(now=now, sender=sender)
    assert sorted(channel for channel, _ in sent) == ["discord", "email"]
    assert all("private-original" not in body for _, body in sent)


def test_unexpected_sender_bug_surfaces_without_replaying_an_ambiguous_send(tmp_path):
    box = NotificationOutbox(MemoryStore(tmp_path / "memory"))
    now = datetime(2026, 11, 8, tzinfo=timezone.utc)
    content = dict.fromkeys(("subject", "plain", "html", "discord"), "test")
    ident = box.enqueue("bug", content, category="test", policy="decision", now=now)
    calls = []

    def broken_after_send(channel, payload):
        calls.append(channel)
        raise RuntimeError("internal sender bug")

    with pytest.raises(RuntimeError, match="internal sender bug"):
        box.flush(now=now, sender=broken_after_send)
    box.flush(now=now + timedelta(minutes=6), sender=lambda channel, _: not calls.append(channel))
    assert calls == ["discord", "email"]
    assert box.receipt(ident)["channels"]["discord"]["status"] == "unknown"


def test_smtp_accepted_then_budget_corruption_is_loud_and_cannot_resend(tmp_path, monkeypatch):
    import smtplib
    from openinvest.services.email_budget import STATE
    from openinvest.services.notifier import send_email_html

    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setenv("EMAIL_SENDER", "sender@example.invalid")
    monkeypatch.setenv("EMAIL_PASSWORD", "synthetic")
    ledger = MemoryStore().root / ".state" / (STATE + ".json")
    sends = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def ehlo(self):
            pass

        def starttls(self, **kwargs):
            pass

        def login(self, *args):
            pass

        def sendmail(self, *args):
            sends.append("accepted")
            ledger.write_text("{broken")
            return {}

    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    for _ in range(2):
        with pytest.raises(ValueError, match="(?i)unreadable email delivery budget"):
            send_email_html(subject="synthetic", plain_body="sample", html_body="sample",
                            receiver="test@example.invalid", max_retries=3, notification_id="fixed-notice")
    assert sends == ["accepted"]


def test_unreadable_account_document_does_not_select_a_different_recipient(tmp_path, monkeypatch):
    from openinvest.services.notifier import _resolve_receiver

    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.invalid")
    store = MemoryStore()
    store.path_of("user").mkdir()
    with pytest.raises(IsADirectoryError):
        _resolve_receiver("sender@example.invalid")
