"""The delayed opportunity content must still be bound to a qualified version and capture."""
import json
import sqlite3
from contextlib import closing

from openinvest.core.memory_store import MemoryStore
from openinvest.services.notification_outbox import validated_delivery_payload


def test_delayed_mixed_notice_only_accepts_bound_facts_sources_and_revision_route(tmp_path, monkeypatch):
    before = {"event_id": "publication", "one_line_claim": "older report", "affected_symbols": ["X"],
              "stance": "risk", "severity": "mid", "_version_id": 1}
    current = {**before, "one_line_claim": "new report", "affected_symbols": ["Y"],
               "stance": "opportunity", "severity": "high", "_version_id": 2}
    source = {"title": "new headline", "url": "https://example.invalid/report", "published_at": "2026-11-06"}
    view = sqlite3.connect(":memory:")
    with closing(view):
        view.execute("CREATE TABLE event_versions (id integer, event_id text, payload_json text)")
        view.execute("INSERT INTO event_versions VALUES(1,'publication',?)", (json.dumps({**before, "reporting_support": {"kind": "fixture"}}),))
        class ReadOnlyEvents:
            def __init__(self, path, *, readonly):
                assert readonly
                # Independent connection per flush; keep the seeded database reusable.
                self.conn = sqlite3.connect(":memory:")
                self.conn.executescript("\n".join(view.iterdump()))
            def _reporting_allowed(self, event, **kwargs):
                return event.get("reporting_support") == {"kind": "fixture"}
            def get_event(self, eid):
                return current
            def get_sources(self, eid):
                return [source]
        monkeypatch.setattr("openinvest.db.event_store.EventStore", ReadOnlyEvents)
        valid = {**current, "affected_symbols": ["X","Y"], "revision_previous": before, "sources": [source]}
        def check(event):
            return validated_delivery_payload(MemoryStore(tmp_path/"memory"), {
                "events": [event], "opportunity_review": True, "account_snapshot_included": False})
        assert not check(valid).get("decision_quality")
        assert not check({**valid, "revision_previous": {**before, "_version_id": 0}}).get("decision_quality")
        # A legacy previous view that adds no routing symbols or risk condition
        # is not a source of facts for this notice.
        current_only = {**valid, "affected_symbols": ["Y"], "revision_previous": {"stance":"opportunity","_version_id":0}}
        assert not check(current_only).get("decision_quality")
        # A source-only version between the historical reference and the current version
        # does not erase the immediately preceding material facts.
        current["_version_id"] = 4
        view.execute("INSERT INTO event_versions VALUES(3,'publication',?)", (json.dumps({**before, "reporting_support": {"kind": "fixture"}}),))
        assert not check({**valid, "_version_id": 4}).get("decision_quality")
        view.execute("UPDATE event_versions SET payload_json=? WHERE id=3", (json.dumps({**before, "stance": "neutral"}),))
        assert check({**valid, "_version_id": 4})["decision_quality"]
        current["_version_id"] = 2
        for changed in [{"one_line_claim": "forged"}, {"severity": "low"}, {"stance": "neutral"},
                        {"affected_symbols": ["Z","Y"]}, {"revision_previous": {**before, "_version_id": 77}},
                        {"revision_previous": {**before, "severity": "high"}},
                        {"_analysis_cause_id": "different"}, {"sources":[]},
                        {"sources":[{**source, "title":"replaced"}]}]:
            assert check({**valid, **changed})["decision_quality"] is True
