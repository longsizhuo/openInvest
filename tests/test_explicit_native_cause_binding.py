"""Explicit HTTP event callbacks cannot omit a still-pending same-product cause."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core.config import load_config, set_config_override
from openinvest.core.memory_store import MemoryStore
from openinvest.core.runner import coordinator, event_brief, session
from openinvest.db.event_store import EventStore
from openinvest.jobs.price_sentinel import _native_bank_moves, _queue_native_bank_hit
from openinvest.services.agent_queue import enqueue_committee
from openinvest.services.notification_outbox import NotificationOutbox
from tests.integrity_helpers import approve_event_reporting
from tests.test_committee_contract import _mock_for_symbol_path, _seed_minimal_memory
from tests.test_native_bank_decision_input import SYMBOL, _tape, _write_current_quote, _write_tape
from tests.test_prepare_committee import _FakePM, _mock_world


OTHER = "TEST.AX"


def _add_event(index, store, event_id, symbol, now, *, grant=True):
    index.upsert_event({"event_id": event_id, "one_line_claim": f"Separate synthetic risk for {symbol}.",
                        "stance": "risk", "severity": "high", "affected_symbols": [symbol], "ts": now.isoformat()})
    version = None
    if grant:
        approve_event_reporting(index, event_id)
        version = index.get_event(event_id)["_version_id"]
    enqueue_committee([symbol], [event_id], memory_root=store.root)
    return version


@pytest.fixture
def native_and_pending(tmp_path, monkeypatch, _mock_world, native_bank_session_clock):
    root = tmp_path / "memory"
    root.mkdir()
    _seed_minimal_memory(root)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", root)
    store = MemoryStore()
    targets = [{"symbol": SYMBOL, "display_name": "Bank gold", "channel": "direct"},
               {"symbol": OTHER, "display_name": "Other instrument", "channel": "direct"}]
    store.write("strategy", "strategy", {"target_assets": targets}, "")
    set_config_override({"event": {"enabled": True, "min_severity": "mid"}})
    now = datetime.now(timezone.utc) - timedelta(seconds=2)
    tape = _tape(now)
    tape["quotes"][-2].update(bid="725", ask="727")
    tape["quotes"][-1].update(bid="720", ask="722")
    _write_tape(store, tape)
    quote, _ = _write_current_quote(store, now - timedelta(seconds=1))
    hits, _ = _native_bank_moves(store, SYMBOL, quote, now, load_config().event)
    recovery, = (hit for hit in hits if hit["basis"] == "native_bank_pullback")
    notice = _queue_native_bank_hit(store, SYMBOL, recovery, policy=load_config().event, eligible=True, now=now)
    with NotificationOutbox(store).connection() as db:
        payload = json.loads(db.execute("SELECT payload FROM notifications WHERE id=?",
                                       (notice["notification_id"],)).fetchone()[0])
    native, = payload["followup"]["event_ids"]
    index = EventStore(str(store.data_root / "db/events.db"))
    native_version = index.get_event(native)["_version_id"]
    enqueue_committee([SYMBOL], [native], event_versions={native: native_version}, memory_root=root,
                      valid_until=payload["followup"]["valid_until"], source_notification_id=notice["notification_id"])
    risk_version = _add_event(index, store, "bank-risk", SYMBOL, now)
    captured = _mock_for_symbol_path(monkeypatch)

    class BankPM(_FakePM):
        def __init__(self):
            super().__init__()
            self.strategy["target_assets"] = targets

    monkeypatch.setattr("openinvest.core.portfolio_manager.PortfolioManager", BankPM)
    monkeypatch.setattr(event_brief, "_get_event_store", lambda: index)
    monkeypatch.setattr(session, "_get_event_store", lambda: index)
    monkeypatch.setattr(coordinator, "resolve_event_brief_multi", event_brief.resolve_event_brief_multi)
    monkeypatch.setattr(session, "build_probability_table_from_ohlc", lambda _: {})
    try:
        yield store, index, now, quote, native, {native: native_version, "bank-risk": risk_version}, captured
    finally:
        index.conn.close()


def _run_explicit(native, symbols):
    return session.run_committee_session(symbols=symbols, event_ids=[native], max_workers=1,
                                         macro_view_override="Synthetic macro",
                                         portfolio_summary_override="Synthetic portfolio",
                                         sentiment_brief_override="Synthetic sentiment")


def test_direct_callback_matches_coordinator_with_second_pending_bank_risk(native_and_pending):
    store, _, _, quote, native, versions, captured = native_and_pending
    direct = _run_explicit(native, [SYMBOL])
    prepared = coordinator.prepare_committee_brief(SYMBOL)
    direct_id = direct["asset_committees"][SYMBOL]["input_health"]["context_id"]
    assert captured[0]["source_event_brief"].event_versions == versions
    for ident in (direct_id, prepared["context_id"]):
        ctx = json.loads((store.root / ".evidence/contexts" / (ident + ".json")).read_text())["payload"]
        assert ctx["source_event_versions"] == versions
        assert ctx["inputs"]["native_bank_quote"] == quote
        assert len(ctx["inputs"]["trigger_requests"]) == 2


def test_direct_batch_keeps_extra_pending_events_scoped_to_their_own_workers(native_and_pending):
    store, index, now, _, native, versions, captured = native_and_pending
    other_version = _add_event(index, store, "other-risk", OTHER, now)
    results = _run_explicit(native, [SYMBOL, OTHER])
    assert results["errors"] == {}
    by_symbol = {call["input_health"]["target_symbol"]: call["source_event_brief"] for call in captured}
    assert by_symbol[SYMBOL].event_versions == versions
    assert "other-risk" not in by_symbol[SYMBOL].event_versions
    assert by_symbol[OTHER].event_versions["other-risk"] == other_version
    assert "bank-risk" not in by_symbol[OTHER].event_versions


def test_unavailable_pending_bank_source_blocks_only_its_worker(native_and_pending):
    store, index, now, _, native, _, captured = native_and_pending
    _add_event(index, store, "unqualified", SYMBOL, now, grant=False)
    results = _run_explicit(native, [SYMBOL, OTHER])
    assert "pending event no longer qualified or unavailable" in results["errors"][SYMBOL]
    assert OTHER not in results["errors"]
    assert [call["input_health"]["target_symbol"] for call in captured] == [OTHER]
    assert "unqualified" not in captured[0]["source_event_brief"].event_versions
