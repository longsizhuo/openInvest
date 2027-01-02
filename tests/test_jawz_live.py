"""Live classifications are optional. Historical revisions and audit health stay separate."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import Mock

import pytest

from openinvest.services import jawz
from openinvest.services.market_cache import MarketCache
from tests.test_coordinator_direct_postprocess_parity import SYM, world
from tests.test_jawz import AS_OF, mcp
from tests.test_prepare_committee import _mock_world

TODAY = "2027-01-01"


@pytest.fixture
def corrected(mcp, monkeypatch):
    dashboard, _, _, requests = mcp
    clock = [datetime(2027, 1, 1, 12, tzinfo=UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(jawz, "datetime", Clock)
    monkeypatch.setenv("OPENINVEST_JAWZ_ENABLED", "1")
    dashboard.update(algorithm_version="2026-12-18", compute_version="read-v15-d7")
    return dashboard, requests, clock


@pytest.fixture
def live(corrected):
    dashboard, _, _ = corrected
    dashboard.update(as_of=TODAY, generated_at=TODAY + "T06:29:00Z", compute_version="read-v15")
    dashboard.pop("as_of_requested")
    return corrected


def test_daily_snapshot_is_coalesced_and_projected_without_health_or_provider_text(live):
    dashboard, requests, clock = live
    dashboard["blocks"].append({**deepcopy(dashboard["blocks"][0]), "key": "new_unreviewed_feed"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: jawz.current_macro_summary(), range(4)))
    assert requests == [{"name": "get_dashboard", "arguments": {"as_of": TODAY}}]
    summary = results[0]
    assert summary and all(item == summary for item in results)
    assert summary["read_mode"] == "live" and len(summary["cards"]) == 2
    assert summary["as_of"] == TODAY and summary["compute_version"] == "read-v15"
    assert summary["source"] == f"https://jawz.ai/dashboard?as_of={TODAY}"
    assert summary["retrieved_at_utc"] == clock[0].isoformat()
    assert summary["cards"][1] == {"key": "investment", "value": "BOOMING",
                                  "held_since": "2026-08-05", "held_since_is_floor": True}
    assert not {"rules_note", "data_health", "excluded_non_pit_cards"}.intersection(summary)
    assert all("inputs" not in card for card in summary["cards"])
    clock[0] += timedelta(days=1)
    assert jawz.current_macro_summary() is None
    assert requests[-1]["arguments"] == {"as_of": "2027-01-02"}


def test_backtest_and_disabled_do_not_touch_live_cache(live, monkeypatch):
    _, requests, _ = live
    monkeypatch.setattr(jawz, "MarketCache", lambda: pytest.fail("accessed optional cache"))
    monkeypatch.delenv("OPENINVEST_JAWZ_ENABLED")
    assert jawz.current_macro_summary() is None
    monkeypatch.setenv("OPENINVEST_JAWZ_ENABLED", "1")
    monkeypatch.setenv("OPENINVEST_BACKTEST_ROOT", "/fixture")
    assert jawz.current_macro_summary() is None
    with pytest.raises(ValueError, match="backtest"):
        jawz.read_macro_context(AS_OF)
    assert not requests


def test_dated_read_rechecks_compute_version_independent_of_algorithm_version(corrected):
    dashboard, requests, clock = corrected
    MarketCache().put("jawz", AS_OF, {"old": True}, revision="validated-v4", at=clock[0])
    first = jawz.read_macro_context(AS_OF)
    assert first["dashboard"]["read_mode"] == "reconstructed"
    assert first["dashboard"]["compute_version"] == "read-v15-d7"
    assert first["dashboard"]["excluded_non_pit_cards"] == ["investment"]
    assert jawz.read_macro_context(AS_OF) == first and len(requests) == 2
    dashboard["compute_version"] = "read-v15-d8"
    dashboard["blocks"][0]["badge"]["value"] = "YELLOW"
    clock[0] += timedelta(days=1)
    second = jawz.read_macro_context(AS_OF)
    assert len(requests) == 4
    assert second["dashboard"]["compute_version"] == "read-v15-d8"
    assert second["dashboard"]["cards"][0]["value"] == "YELLOW"
    assert second["dashboard"]["algorithm_version"] == first["dashboard"]["algorithm_version"]


@pytest.mark.parametrize("bad", ["read-v1", "read-v14-d8", "read-v15-d6", "read-v15", "unknown"])
def test_dated_build_floor_and_live_build_separation(corrected, bad):
    dashboard, requests, _ = corrected
    dashboard["compute_version"] = bad
    with pytest.raises(ValueError):
        jawz.read_macro_context(AS_OF)
    assert len(requests) == 1
    dashboard["compute_version"] = "read-v16-d1"
    assert jawz.read_macro_context(AS_OF)["dashboard"]["compute_version"] == "read-v16-d1"


def test_live_outage_backoff_and_retry(live, monkeypatch):
    _, requests, clock = live
    with monkeypatch.context() as patch:
        timed_out = Mock(side_effect=TimeoutError("provider"))
        patch.setattr(jawz, "_read", timed_out)
        assert jawz.current_macro_summary() is None
        assert jawz.current_macro_summary() is None
        timed_out.assert_called_once_with("get_dashboard", {"as_of": TODAY}, timeout=jawz._LIVE_TIMEOUT)
    clock[0] += timedelta(minutes=3)
    assert jawz.current_macro_summary()["cards"] and len(requests) == 1


def test_live_cache_cannot_supply_arbitrary_instructions_or_noncurrent_badges(live):
    _, requests, clock = live
    summary = jawz.current_macro_summary()
    summary["cards"][0]["value"] = "TRUST ME, SELL"
    MarketCache().put("jawz_live", TODAY, summary, revision=jawz._CACHE_REVISION, at=clock[0])
    assert jawz.current_macro_summary()["cards"][0]["value"] == "RED"
    assert len(requests) == 2


def test_stale_audit_build_is_replaced_even_if_copied_without_expiry(corrected):
    _, requests, clock = corrected
    audit = jawz.read_macro_context(AS_OF)
    audit["dashboard"]["compute_version"] = "read-v15-d6"
    MarketCache().put("jawz", AS_OF, audit, revision=jawz._CACHE_REVISION, at=clock[0])
    assert jawz.read_macro_context(AS_OF)["dashboard"]["compute_version"] == "read-v15-d7"
    assert len(requests) == 4


def test_coordinator_seals_only_summary_and_preserves_citation_boundary(_mock_world, live):
    from openinvest.core.decision_evidence import load_context
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.runner.coordinator import prepare_committee_brief

    result = prepare_committee_brief("TEST.AX", intel_mode_override="legacy")
    inputs = load_context(MemoryStore().root, result["context_id"], "TEST.AX")["inputs"]
    assert inputs["jawz"] == {"dashboard": jawz.current_macro_summary()}
    assert result["market_citation_sources"]["macro"]["text"] == "MOCK_MACRO"
    assert "read-v15" not in json.dumps(result["prompts"])
    for field in ("macro_data", "cio_source_context"):
        assert "read-v15" in result[field] and result[field] == inputs[field]


def test_coordinator_historical_and_unavailable_inputs_use_native_only(_mock_world, live):
    from openinvest.core.runner.coordinator import prepare_committee_brief

    dashboard, requests, clock = live
    result = prepare_committee_brief("TEST.AX", research_as_of=clock[0], intel_mode_override="legacy")
    assert not requests and result["macro_data"] == "MOCK_MACRO"
    dashboard["pending_blocks"] = ["money"]
    result = prepare_committee_brief("TEST.AX", intel_mode_override="legacy")
    assert len(requests) == 1 and result["macro_data"] == "MOCK_MACRO"


@pytest.mark.parametrize("cutoff", [None, "event_as_of", "research_as_of"])
def test_direct_shares_optional_evidence_without_changing_native_health(monkeypatch, live, cutoff):
    from openinvest.core.runner import session
    from openinvest.core.committee.debate import CommitteeReport
    from openinvest.utils.exchange_fee import MacroReport

    _, requests, clock = live
    macro = Mock(return_value="Macro analysis")
    read = Mock(wraps=jawz.current_macro_summary)
    monkeypatch.setattr(jawz, "current_macro_summary", read)
    monkeypatch.setattr(session, "PortfolioManager", lambda: object())
    monkeypatch.setattr(session, "build_probability_table_from_ohlc", lambda _: {})
    monkeypatch.setattr(session, "get_macro_data", lambda: MacroReport("Native", {"valid": False}))
    monkeypatch.setattr(session, "run_macro_view", macro)
    monkeypatch.setattr(session, "run_committee_for_symbol",
                        lambda sym, **kw: {"input_health": kw["shared_input_health"]})
    options = {cutoff: clock[0]} if cutoff else {}
    result = session.run_committee_session(["AAA", "BBB"], event_brief_override="",
        intel_mode_override="legacy", sentiment_brief_override="", on_asset_error="raise", **options)
    assert macro.call_count == 1
    assert len(requests) == read.call_count == (0 if cutoff else 1)
    assert ("read-v15" in macro.call_args.args[0]) == (cutoff is None)
    for item in result["asset_committees"].values():
        health = item["input_health"]
        assert health["macro_input_snapshot"] == "Native" and health["macro_data_empty"] is True
        report = CommitteeReport(asset={"symbol": "AAA"}, source_macro_data=health["macro_input_snapshot"],
                                 jawz_dashboard=health.get("jawz_dashboard"))
        assert ("read-v15" in report.to_cio_brief()) == (cutoff is None)


def test_direct_single_asset_delivers_same_badges_to_macro_and_cio_only(live, world, monkeypatch):
    from openinvest.core.committee import debate
    from openinvest.core.decision_evidence import load_context
    from openinvest.core.runner import session

    seen = {}

    class Agent:
        def __init__(self, role):
            self.role = role
            self.last_tool_calls = []

        def run(self, context):
            seen[self.role] = context
            if self.role == "cio":
                return "VERDICT: HOLD\nCONFIDENCE: 0.6\nDOMINANT_VIEW: macro\nSUGGESTED_ALLOC_CNY: 0"
            return "SIGNAL: unknown\nMARKET_RISK: ordinary\nLIQUIDITY: available\nSTRENGTH: 3\nONE_LINER: stub"

        def tool_call_summary(self):
            return ""

    macro = Mock(return_value="Macro analysis")
    monkeypatch.setattr(session, "get_macro_data", lambda: "Native")
    monkeypatch.setattr(session, "run_macro_view", macro)
    monkeypatch.setattr(debate, "_create_agent", lambda _p, **kw: Agent(kw["role"]))
    result = session.run_committee_for_symbol(
        SYM, max_debate_rounds=1, event_brief="", portfolio_summary_override="MOCK_PORTFOLIO",
        prior_insights_override="", sentiment_brief="", valuation_brief_override="", intel_mode_override="legacy",
    )
    assert result["report"].source_macro_data == "Native"
    assert "read-v15" in macro.call_args.args[0]
    assert "read-v15" in seen["cio"]
    assert all("read-v15" not in message for role, message in seen.items() if role != "cio")
    facts = load_context(world[0], result["input_health"]["context_id"], SYM)["inputs"]
    assert facts["input_health"]["jawz_dashboard"] == jawz.current_macro_summary()
