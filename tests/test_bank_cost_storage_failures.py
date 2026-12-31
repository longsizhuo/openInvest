"""Storage failures in private review checks must not look like absent account authority."""

from datetime import datetime, timezone
import json
import sqlite3

import pytest

from openinvest.core.memory_store import MemoryStore
from openinvest.services.analysis_targets import qualified_holdings
from openinvest.services.bank_cost_opportunity import CATEGORY, _no_submission, request_current, review_current
from openinvest.services.notification_outbox import NotificationOutbox


def test_uninitialized_or_empty_account_is_distinct_from_unreadable_history(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    assert qualified_holdings(store) == {}
    store.write("strategy", "strategy", {"target_assets": []}, "")
    store.write("user", "user", {}, "")
    store.write("portfolio", "portfolio", {"holdings": [], "cash": {}}, "")
    assert qualified_holdings(store) == {}
    (store.root / "portfolio_history.jsonl").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="account_source_history_unavailable"):
        qualified_holdings(store)


def test_missing_and_corrupt_outboxes_have_distinct_outcomes(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    now = datetime.now(timezone.utc)
    assert not request_current(store, "unknown", now=now)
    assert not review_current(store, {"symbol": "unrelated"}, now=now)
    assert _no_submission(store, {}, None)
    path = store.data_root / "db/notification_outbox.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"this existing file is not a SQLite database")
    with pytest.raises(sqlite3.DatabaseError):
        request_current(store, "unknown", now=now)
    with pytest.raises(sqlite3.DatabaseError):
        _no_submission(store, {}, None)


def test_corrupt_private_payload_and_queue_journal_are_visible(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    now = datetime.now(timezone.utc)
    box = NotificationOutbox(store)
    ident = box.enqueue(
        "contract-test",
        {"bank_cost_review": {}, "followup": {"symbols": [], "event_ids": []}},
        category=CATEGORY,
        policy="internal",
        now=now,
    )
    with box.connection() as db:
        db.execute("UPDATE notifications SET payload=? WHERE id=?", ("{", ident))
    with pytest.raises(json.JSONDecodeError):
        request_current(store, ident, now=now)
    journal = store.root / ".agent_queue/committees.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _no_submission(store, {}, None)
