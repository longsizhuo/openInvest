"""The signed packet used by both committee entry points survives context sealing."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from openinvest.core import decision_evidence, memory_store, portfolio_manager
from openinvest.core.committee import debate
from openinvest.core.committee.evidence import research_context
from openinvest.core.runner import coordinator, session
from openinvest.services import research_bundle
from openinvest.utils import exchange_fee
from tests.test_committee_contract import _make_hold_cio_agent_factory, _seed_minimal_memory
from tests.test_prepare_committee import _mock_world


CLOCK = datetime(2026, 3, 1, tzinfo=timezone.utc)


@pytest.fixture
def account(tmp_path, monkeypatch, _mock_world):
    """Both paths read the same real memory files, local market fixture and clock."""
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", tmp_path / "memory")
    store = memory_store.MemoryStore()
    _seed_minimal_memory(store.root)
    store.update_fields("strategy", target_assets=[{"symbol": symbol} for symbol in ("AAA", "BBB")])
    monkeypatch.setattr(portfolio_manager, "PortfolioManager", session.PortfolioManager)
    for key in ("get_history_data", "analyze_multi_timeframe"):
        monkeypatch.setattr(session, key, getattr(exchange_fee, key))
    for key in ("load_prior_insights", "load_valuation_brief"):
        monkeypatch.setattr(session, key, getattr(coordinator, key))
    monkeypatch.setattr(session, "build_probability_table_from_ohlc", lambda *_: {})
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: CLOCK)
    return store


def direct(symbols, ref, **kwargs):
    return session.run_committee_session(
        symbols, research_bundle_ref=ref, max_workers=1, on_asset_error="raise",
        portfolio_summary_override="MOCK_PORTFOLIO", macro_view_override="MOCK_MACRO",
        event_brief_override="", sentiment_brief_override="MOCK_SENTIMENT",
        max_debate_rounds=1, **kwargs,
    )["asset_committees"]


def test_whole_bundle_once_then_identical_role_inputs_and_bound_account(account, research_publication, monkeypatch):
    ref = research_publication(account.data_root)
    calls = []
    resolve = research_bundle.resolve_research_view

    def track(ref, at, use, *, root):
        calls.append((ref, at, use, root))
        return resolve(ref, at, use, root=root)

    monkeypatch.setattr(research_bundle, "resolve_research_view", track)
    received = {"AAA": {}, "BBB": {}}

    def agent(prompt, **kw):
        return _make_hold_cio_agent_factory(received[kw["asset"]])(prompt, **kw)

    monkeypatch.setattr(debate, "_create_agent", agent)
    results = direct(["AAA", "BBB"], ref)
    lookup = (ref, CLOCK, "advice", account.data_root)
    # The session resolves the shared bundle once; each persisted decision
    # revalidates its own authority immediately before publication.
    assert calls == [lookup] * (1 + len(results))
    for symbol, result in results.items():
        health = result["input_health"]
        path = account.root / ".evidence" / "decisions" / (health["decision_id"] + ".json")
        sealed = json.loads(path.read_text())["payload"]
        assert (sealed["symbol"], sealed["context_id"]) == (symbol, health["context_id"])
    calls.clear()
    brief = coordinator.prepare_committee_brief("AAA", research_bundle_ref=ref)
    assert calls == [lookup]

    displayed = brief["research_view"]
    assert displayed == results["AAA"]["research_view"]
    assert displayed["parameters"] == {
        "annualized_volatility": {"value": 0.3, "kind": "descriptive_risk", "unit": "fraction_per_sqrt_year"},
        "target_weight": {"value": 0.6, "kind": "predictive", "unit": "fraction"},
    }
    assert results["BBB"]["research_view"]["parameters"]["target_weight"]["value"] == 0.3
    for role in ("quant", "risk", "cio"):
        assert research_context(displayed) in received["AAA"][role]
        assert "factor_score" not in received["AAA"][role]
    for role, prompt in brief["prompts"].items():
        if role != "macro_strategist":
            assert research_context(displayed) in prompt
    assert "factor_score" not in json.dumps(brief)
    ids = [brief["context_id"], results["AAA"]["input_health"]["context_id"]]
    assert ids[0] != ids[1]
    contexts = [decision_evidence.load_context(account.root, ident, "AAA") for ident in ids]
    for context in contexts:
        assert context["inputs"]["research_view"] == displayed
        assert context["inputs"]["research_view"]["bundle_ref"] == ref
        assert context["inputs"]["research_view"]["parent_hashes"]
        assert context["inputs"]["ledger_evidence"]["content_sha256"] == context["account_evidence_fingerprint"]
    assert contexts[0]["inputs"]["position_facts"] == contexts[1]["inputs"]["position_facts"]

    with pytest.raises(ValueError, match="does not match"):
        decision_evidence.load_context(account.root, ids[0], "AAA", expected_research_bundle_ref=None)
    account.update_fields("portfolio", cash={"CNY": 1.0})
    with pytest.raises(ValueError, match="changed after prepare"):
        decision_evidence.load_context(account.root, ids[0], "AAA", expected_research_bundle_ref=ref)


def test_submission_rechecks_eligibility_in_both_paths(account, research_publication, monkeypatch):
    ref = research_publication(account.data_root)
    brief = coordinator.prepare_committee_brief("AAA", research_bundle_ref=ref)
    monkeypatch.setattr(debate, "_create_agent", _make_hold_cio_agent_factory({}))
    persist = debate._persist

    def revoke_then_persist(*args, **kwargs):
        path = account.data_root / "integrity/research_authority.json"
        authority = json.loads(path.read_text())
        authority["revoked_sha256"] = [ref["sha256"]]
        path.write_text(json.dumps(authority))
        persist(*args, **kwargs)

    monkeypatch.setattr(debate, "_persist", revoke_then_persist)
    verdict = direct(["AAA"], ref)["AAA"]["verdict"]
    assert verdict["decision_status"] == "DATA_UNTRUSTED"
    assert verdict["verdict"] == "UNCLEAR"
    assert verdict["alloc_cny"] == 0
    evidence = json.loads((account.root / ".evidence/decisions" / f"{verdict['decision_id']}.json").read_text())
    health = evidence["payload"]["input_health"]
    assert "lost eligibility" in health["context_error"]
    assert health["research_view"] == brief["research_view"]
    assert health["context_id"] == evidence["payload"]["context_id"]
    with pytest.raises(ValueError, match="DATA_UNTRUSTED.*lost eligibility"):
        coordinator.save_committee_transcript("AAA", "=== CIO ===\nVERDICT: HOLD", context_id=brief["context_id"])


def test_optional_expiry_before_prepare_and_after_use(account, research_publication):
    expiry = CLOCK + timedelta(minutes=1)
    ref = research_publication(account.data_root, expires_at=expiry.isoformat())
    prepared = coordinator.prepare_committee_brief("AAA", research_bundle_ref=ref)
    with pytest.raises(ValueError, match="expired or lost eligibility"):
        decision_evidence.load_context(account.root, prepared["context_id"], "AAA", now=expiry)
    expired = research_publication(account.data_root, version="old", expires_at=CLOCK.isoformat())
    brief = coordinator.prepare_committee_brief("AAA", research_bundle_ref=expired)
    assert brief["research_view"]["reason"] == "expired"
    assert brief["research_view"]["parameters"] == {}
    assert "QUALIFIED PUBLIC RESEARCH" not in json.dumps(brief["prompts"])
    assert decision_evidence.load_context(account.root, brief["context_id"], "AAA")["inputs"]["market_data"] == "MOCK_MARKET"
    # A cache response for a new request must report the current reason for omission.
    path = account.data_root / "integrity/research_authority.json"
    authority = json.loads(path.read_text())
    authority["revoked_sha256"].append(expired["sha256"])
    path.write_text(json.dumps(authority))
    with pytest.raises(ValueError, match="cached decision"):
        decision_evidence.load_context(account.root, brief["context_id"], "AAA", expected_research_bundle_ref=expired)


def test_historical_cutoff_and_public_advisory_mode(account, research_publication, monkeypatch):
    ref = research_publication(account.data_root)
    at = datetime(2025, 1, 2, tzinfo=timezone.utc)
    # Exercise session-level event replay with the actual publication cutoff.
    monkeypatch.setattr(session, "run_committee", lambda *args, **kw: {})
    row = direct(["AAA"], ref, event_as_of=at)["AAA"]
    assert row["research_view"]["reason"] == "not_yet_available"
    with pytest.raises(ValueError, match="later than"):
        direct(["AAA"], ref, event_as_of=at, research_as_of=CLOCK)
    with pytest.raises(ValueError, match="later than"):
        coordinator.prepare_committee_brief("AAA", research_bundle_ref=ref, research_as_of=CLOCK + timedelta(seconds=1))
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
    with pytest.raises(ValueError, match="local account context"):
        direct(["AAA"], ref)


def test_cache_requires_current_projection_while_submission_rechecks_used_fields(account, research_publication):
    ref = research_publication(account.data_root, approved=("annualized_volatility",))
    ident = coordinator.prepare_committee_brief("AAA", research_bundle_ref=ref)["context_id"]
    path = account.data_root / "integrity/research_authority.json"
    authority = json.loads(path.read_text())
    grants = authority["approvals"][ref["sha256"]]
    grants["target_weight"] = grants["annualized_volatility"]
    path.write_text(json.dumps(authority))
    assert decision_evidence.load_context(account.root, ident, "AAA")["context_id"] == ident
    with pytest.raises(ValueError, match="cached decision"):
        decision_evidence.load_context(account.root, ident, "AAA", expected_research_bundle_ref=ref)
    del grants["annualized_volatility"]
    path.write_text(json.dumps(authority))
    with pytest.raises(ValueError, match="lost eligibility"):
        decision_evidence.load_context(account.root, ident, "AAA")


@pytest.mark.parametrize("review", ["field", "parent"])
def test_corrected_approval_cannot_retroactively_qualify_shown_inputs(account, research_publication, review, monkeypatch):
    ref = research_publication(account.data_root)
    prepared = coordinator.prepare_committee_brief("AAA", research_bundle_ref=ref)
    corrected_at = (CLOCK + timedelta(minutes=5)).isoformat()
    if review == "field":
        path = account.data_root / "integrity/research_authority.json"
        registry = json.loads(path.read_text())
        registry["approvals"][ref["sha256"]]["target_weight"]["reviewed_at"] = corrected_at
    else:
        path = account.data_root / "integrity/eligibility.json"
        registry = json.loads(path.read_text())
        registry["artifacts"]["test:dataset"]["reviewed_at"] = corrected_at
    path.write_text(json.dumps(registry))
    submitted = CLOCK + timedelta(minutes=10)
    monkeypatch.setattr(decision_evidence, "utc_now", lambda: submitted)
    current = research_bundle.resolve_research_view(ref, submitted, "advice", root=account.data_root)
    assert current["assets"]["AAA"]["target_weight"] == 0.6
    with pytest.raises(ValueError, match="lost eligibility"):
        decision_evidence.load_context(account.root, prepared["context_id"], "AAA")


def test_public_research_request_cannot_open_private_cache_or_account(tmp_path, monkeypatch, capfd):
    import argparse
    import asyncio
    from mcp.server.fastmcp.exceptions import ToolError
    from openinvest.connectors.mcp_server import run_committee
    from tests.test_run_committee_cached import PERSIST_MD, _cli_env

    commands, transcript = _cli_env(monkeypatch, tmp_path, PERSIST_MD)
    assert transcript.exists()
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")

    def private_read(*args, **kwargs):
        pytest.fail("public research request reached the local account or daily cache")

    monkeypatch.setattr(memory_store, "MemoryStore", private_read)
    monkeypatch.setattr(portfolio_manager, "PortfolioManager", private_read)
    ref = {"universe_id": "public-us", "version": "v1", "sha256": "a" * 64}
    path = tmp_path / "ref.json"
    path.write_text(json.dumps(ref))
    with pytest.raises(SystemExit) as exit_status:
        commands.cmd_run_committee(argparse.Namespace(symbol="AAPL", research_bundle_ref=path, force=False))
    assert exit_status.value.code == 1
    assert "local account context" in json.loads(capfd.readouterr().out)["error"]
    with pytest.raises(ToolError, match="local account context"):
        asyncio.run(run_committee(symbol="AAPL", research_bundle_ref=ref))
