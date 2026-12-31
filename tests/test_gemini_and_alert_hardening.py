"""Regression tests for Gemini backend support, 402 circuit breaker, expired news disposition,
provider-unavailable alert copy, and GovernanceReads single-read/retry behavior."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openinvest.capabilities.sdk_agent import SDKAgent
from openinvest.core.evidence_eligibility import Eligibility
from openinvest.jobs.job_watchdog import find_agent_backlog
from openinvest.services import agent_queue as q
from openinvest.services.event_normalizer import normalize
from openinvest.services.news_sources import RawNewsItem
from openinvest.services.notification_outbox import _quality_reason
from openinvest.services.source_reporting import (
    GovernanceReads,
    GovernanceViewChanged,
    ReportingPolicy,
)
from openinvest.utils import llm as llm_utils


class _HTTPStatusError(Exception):
    def __init__(self, status_code: int, message: str = "provider error"):
        super().__init__(message)
        self.status_code = status_code


# ---------- 1. Gemini backend config & SDKAgent ----------

def test_gemini_provider_resolves_key_base_url_and_default_model(monkeypatch):
    for var in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "GOOGLE_API_KEY", "GEMINI_BASE_URL", "GEMINI_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

    key, base, model, provider = llm_utils.get_llm_config()
    assert key == "test-gemini-key"
    assert base == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert model == "gemini-3-flash-preview"
    assert provider == "gemini"
    assert llm_utils.is_gemini() is True


def test_ambient_gemini_key_does_not_leak_into_default_deepseek_route(monkeypatch):
    for var in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_PROVIDER", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-key")

    key, base, model, provider = llm_utils.get_llm_config_safe()
    assert key is None
    assert base == "https://api.deepseek.com"
    assert model == "deepseek-v4-flash"
    assert provider == "openai"


def test_sdk_agent_accepts_gemini_provider_and_preserves_tool_extra_content():
    tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="get_macro_snapshot", arguments="{}"),
        extra_content={"google": {"thought_signature": "sig-abc-123"}},
    )
    first_resp = SimpleNamespace(
        id="r1",
        model="gemini-4-neon",
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None),
        choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content="", tool_calls=[tc], refusal=None))],
    )
    second_resp = SimpleNamespace(
        id="r2",
        model="gemini-4-neon",
        usage=SimpleNamespace(prompt_tokens=20, completion_tokens=8, prompt_tokens_details=None),
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="FINAL ANSWER", tool_calls=[], refusal=None))],
    )
    captured_messages = []

    def fake_create(**kwargs):
        captured_messages.append(json.loads(json.dumps(kwargs["messages"])))
        return first_resp if len(captured_messages) == 1 else second_resp

    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = fake_create

    with (
        patch("openinvest.capabilities.sdk_agent.OpenAI", return_value=fake_client),
        patch("openinvest.capabilities.sdk_agent.execute_tool_call", return_value='{"vix": 17}'),
        patch("openinvest.capabilities.sdk_agent.record_llm_call"),
        patch("openinvest.capabilities.sdk_agent.record_tool_call"),
    ):
        agent = SDKAgent(
            system_prompt="sys",
            model="gemini-4-neon",
            api_key="test-gemini-key",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            provider="gemini",
            enable_tools=True,
        )
        out = agent.run("check macro")

    assert out == "FINAL ANSWER"
    assert len(captured_messages) == 2
    assistant_turn = captured_messages[1][2]
    assert assistant_turn["role"] == "assistant"
    assert assistant_turn["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig-abc-123"}}


# ---------- 2. Normalizer telemetry provider + 402 circuit breaker ----------

def test_normalize_circuit_breaks_on_http_402_without_hammering_remaining_batches(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    items = [RawNewsItem(src_name="rss:x", title=f"t{i}", url=f"https://example.invalid/{i}", snippet="s") for i in range(60)]
    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = _HTTPStatusError(402, "Insufficient Balance")
    stats = {}

    with patch("openai.OpenAI", return_value=fake_client):
        out = normalize(items, skip_embedding=True, stats=stats)

    assert out == []
    # 60 items -> 3 batches (25 + 25 + 10), but only 1 network call is made before breaking.
    assert fake_client.chat.completions.create.call_count == 1
    assert stats["batches"] == 3
    assert stats["failed_batches"] == 3
    assert stats["aborted_fatal_status"] == 402


def test_normalize_passes_active_provider_to_telemetry_and_omits_deepseek_extra_body(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "gemini-4-hydrogen")
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    msg = MagicMock()
    msg.content = json.dumps({"events": [{"idx": 0, "one_line_claim": "Fed holds rates", "stance": "neutral", "severity": "low"}]})
    resp = MagicMock(choices=[MagicMock(message=msg)], usage=MagicMock(prompt_tokens=10, completion_tokens=5))
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = resp
    recorded_metas = []

    with (
        patch("openai.OpenAI", return_value=fake_client),
        patch("openinvest.services.event_normalizer.record_llm_call", side_effect=lambda meta, **kw: recorded_metas.append(meta)),
    ):
        out = normalize([RawNewsItem(src_name="rss:x", title="Fed", url="https://example.invalid/1", snippet="s")], skip_embedding=True)

    assert len(out) == 1
    assert recorded_metas[0].provider == "gemini"
    assert recorded_metas[0].model == "gemini-4-hydrogen"
    assert "extra_body" not in fake_client.chat.completions.create.call_args.kwargs


# ---------- 3. Expired news bulk disposition ----------

def test_dispose_expired_news_clears_expired_only_and_writes_audit_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    old_time = now - timedelta(hours=72)
    fresh_time = now - timedelta(hours=2)

    monkeypatch.setattr(q, "_now", lambda: old_time)
    q.enqueue_news([
        RawNewsItem(src_name="rss:a", title="Old 1", url="https://example.invalid/old1", snippet="s1"),
        RawNewsItem(src_name="rss:a", title="Old 2", url="https://example.invalid/old2", snippet="s2"),
    ])
    monkeypatch.setattr(q, "_now", lambda: fresh_time)
    q.enqueue_news([
        RawNewsItem(src_name="rss:a", title="Fresh 1", url="https://example.invalid/fresh1", snippet="s3"),
    ])

    preview = q.dispose_expired_news(dry_run=True, now=now)
    assert preview["disposed"] == 2 and preview["remaining_active"] == 1
    assert len(q.pending_news_items(now, include_expired=True)) == 3

    with pytest.raises(ValueError, match="older_than_hours"):
        q.dispose_expired_news(older_than_hours=12, now=now)

    done = q.dispose_expired_news(operator="tester", reason="402_outage_cleanup", now=now)
    assert done["disposed"] == 2
    assert done["remaining_active"] == 1
    assert done["remaining_expired"] == 0
    assert done["audit_sha256"]

    # Active item survives intact; expired backlog is cleared from watchdog.
    remaining = q.pending_news_items(now, include_expired=True)
    assert len(remaining) == 1 and remaining[0]["url"] == "https://example.invalid/fresh1"
    assert find_agent_backlog(now) == []

    # Audit receipt exists and explicitly states completed=False.
    audit_lines = (tmp_path / "memory/.agent_queue/news_expired_dispositions.jsonl").read_text().splitlines()
    assert len(audit_lines) == 1
    env = json.loads(audit_lines[0])
    assert env["payload"]["disposed_count"] == 2
    assert env["payload"]["completed"] is False
    assert env["payload"]["qualification_granted"] is False


# ---------- 4. Provider-unavailable notification wording ----------

def test_quality_reason_distinguishes_provider_unavailable_from_data_verification():
    provider_decision = {
        "symbol": "1024.HK",
        "validated_proposal": {"decision_status": "DATA_UNTRUSTED", "hold_reason": "provider_unavailable"},
        "input_health": {},
    }
    assert _quality_reason(provider_decision) == "模型服务暂时不可用，本轮未能完成分析。"

    data_decision = {
        "symbol": "1024.HK",
        "validated_proposal": {"decision_status": "DATA_UNTRUSTED", "hold_reason": "stale_price"},
        "input_health": {},
    }
    assert _quality_reason(data_decision) == "行情、账户或来源证据未通过核验。"


# ---------- 5. GovernanceReads single-read & transient retry ----------

def test_reporting_policy_parses_eligibility_once_and_governance_reads_retries_transient_race(tmp_path, monkeypatch):
    integ = tmp_path / "integrity"
    integ.mkdir()
    (integ / "exclusions.jsonl").write_text(json.dumps({"artifact_id": "event:revoked"}) + "\n")
    (integ / "eligibility.json").write_text(json.dumps({
        "schema": 1,
        "artifacts": {
            "event:child": {"parents": ["event:revoked"], "sha256": "a" * 64, "origin": "derived",
                            "source_validity": "valid", "allowed_uses": ["advice"],
                            "review_id": "r1", "reviewed_at": "2026-12-01T00:00:00Z"},
        },
    }))

    real_loads = json.loads
    reg_loads = []

    def counting_loads(text, *args, **kwargs):
        obj = real_loads(text, *args, **kwargs)
        if isinstance(obj, dict) and obj.get("schema") == 1 and "artifacts" in obj:
            reg_loads.append(1)
        return obj

    monkeypatch.setattr("openinvest.services.source_reporting.json.loads", counting_loads)
    policy = ReportingPolicy(tmp_path)
    assert len(reg_loads) == 1
    assert "event:revoked" in policy.excluded_ids()
    assert "event:child" in policy.excluded_ids()
    assert "event:child" in policy._state()[0]

    # Simulate one transient mid-read change: GovernanceReads.get should retry and succeed.
    views = GovernanceReads()
    orig_identity = GovernanceReads.identity
    calls = {"n": 0}

    def flaky_identity(root):
        calls["n"] += 1
        base = orig_identity(root)
        # First check vs post-read check differ once, then stabilize.
        return ("transient", calls["n"]) if calls["n"] == 2 else base

    monkeypatch.setattr(GovernanceReads, "identity", staticmethod(flaky_identity))
    got = views.get(tmp_path)
    assert isinstance(got, ReportingPolicy)

    # Persistent mutation on every attempt must still fail closed with GovernanceViewChanged.
    monkeypatch.setattr(GovernanceReads, "identity", staticmethod(lambda root: ("changing", calls.__setitem__("n", calls["n"] + 1) or calls["n"])))
    with pytest.raises(GovernanceViewChanged):
        GovernanceReads().get(tmp_path)
