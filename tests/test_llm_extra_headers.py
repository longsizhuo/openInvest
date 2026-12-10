"""Tests for LLM_EXTRA_HEADERS parsing and propagation across OpenAI clients (#580)."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openinvest.utils.llm import get_llm_extra_headers, openai_client_kwargs


class TestGetLlmExtraHeaders:
    def test_unset_or_blank_returns_empty(self, monkeypatch):
        monkeypatch.delenv("LLM_EXTRA_HEADERS", raising=False)
        assert get_llm_extra_headers() == {}
        assert get_llm_extra_headers("") == {}
        assert get_llm_extra_headers("   \t  ") == {}

    def test_valid_json_object(self, monkeypatch):
        monkeypatch.setenv(
            "LLM_EXTRA_HEADERS",
            json.dumps({"x-opencode-session": "sess-01", " X-Tenant-ID ": "t-9"}),
        )
        assert get_llm_extra_headers() == {
            "x-opencode-session": "sess-01",
            "X-Tenant-ID": "t-9",
        }

    def test_invalid_json_raises_without_leaking_secret(self):
        secret = "super-secret-token-value"
        with pytest.raises(ValueError, match="不是合法 JSON") as exc_info:
            get_llm_extra_headers(f'{{"x-token": "{secret}"')
        assert secret not in str(exc_info.value)

    @pytest.mark.parametrize("raw", ["[]", '"str"', "123", "true"])
    def test_non_object_json_raises(self, raw):
        with pytest.raises(ValueError, match="必须是 JSON 对象"):
            get_llm_extra_headers(raw)

    @pytest.mark.parametrize(
        "payload",
        [
            {"": "v"},
            {"   ": "v"},
            {"x-num": 123},
            {"x-bool": True},
            {"x-none": None},
            {"x-bad\r\n": "v"},
            {"x-val": "line1\nline2"},
        ],
    )
    def test_invalid_header_entries_raise(self, payload):
        with pytest.raises(ValueError):
            get_llm_extra_headers(json.dumps(payload))


class TestOpenAIClientKwargs:
    def test_omits_default_headers_when_unset(self, monkeypatch):
        monkeypatch.delenv("LLM_EXTRA_HEADERS", raising=False)
        kw = openai_client_kwargs("sk-test", "https://example.com/v1", max_retries=0)
        assert kw == {
            "api_key": "sk-test",
            "base_url": "https://example.com/v1",
            "max_retries": 0,
        }
        assert "default_headers" not in kw

    def test_attaches_default_headers_from_env(self, monkeypatch):
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-opencode-session": "s-42"}')
        kw = openai_client_kwargs("sk-test", "https://opencode.ai/zen/go/v1")
        assert kw["default_headers"] == {"x-opencode-session": "s-42"}

    def test_merges_explicit_default_headers(self, monkeypatch):
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-a": "1", "x-b": "2"}')
        kw = openai_client_kwargs(
            "sk-test",
            "https://example.com/v1",
            default_headers={"x-b": "override", "x-c": "3"},
        )
        assert kw["default_headers"] == {"x-a": "1", "x-b": "override", "x-c": "3"}


class TestPropagation:
    def test_sdk_agent_passes_extra_headers(self, monkeypatch):
        from openinvest.capabilities.sdk_agent import SDKAgent

        monkeypatch.setenv("LLM_API_KEY", "sk-test")
        monkeypatch.setenv("LLM_BASE_URL", "https://opencode.ai/zen/go/v1")
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-opencode-session": "sdk-sess"}')

        captured = {}

        class _FakeOpenAI:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        with patch("openai.OpenAI", _FakeOpenAI):
            SDKAgent(role_name="macro", system_prompt="hi")

        assert captured["api_key"] == "sk-test"
        assert captured["base_url"] == "https://opencode.ai/zen/go/v1"
        assert captured["max_retries"] == 0
        assert captured["default_headers"] == {"x-opencode-session": "sdk-sess"}

    def test_event_normalizer_passes_extra_headers(self, monkeypatch):
        from openinvest.services.event_normalizer import _normalize_batch
        from openinvest.utils.news_fetcher import RawNewsItem

        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-opencode-session": "ev-sess"}')

        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"events": []}'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )
        fake_client = MagicMock()
        fake_client.chat.completions.create.return_value = fake_resp

        item = RawNewsItem(
            title="Test",
            snippet="Snippet",
            src_name="rss",
            url="https://example.com/1",
            published_at="2026-01-01T00:00:00Z",
            fetched_at="2026-01-01T00:00:00Z",
        )
        with patch("openai.OpenAI", return_value=fake_client) as mock_cls:
            _normalize_batch(
                [item],
                start_idx=0,
                api_key="sk-test",
                base_url="https://opencode.ai/zen/go/v1",
                model="test-model",
            )
        mock_cls.assert_called_once_with(
            api_key="sk-test",
            base_url="https://opencode.ai/zen/go/v1",
            default_headers={"x-opencode-session": "ev-sess"},
        )

    def test_holdings_import_passes_extra_headers(self, monkeypatch):
        from openinvest.services.holdings_import import _parse_holdings_with_llm

        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-opencode-session": "imp-sess"}')

        fake_resp = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content='{"cash": {"CNY": 100}, "holdings": []}')
                )
            ]
        )
        fake_client = MagicMock()
        fake_client.chat.completions.create.return_value = fake_resp

        with patch("openai.OpenAI", return_value=fake_client) as mock_cls:
            out = _parse_holdings_with_llm(
                "现金 100 元",
                api_key="sk-test",
                base_url="https://opencode.ai/zen/go/v1",
                model="test-model",
            )
        assert out["cash"] == {"CNY": 100}
        mock_cls.assert_called_once_with(
            api_key="sk-test",
            base_url="https://opencode.ai/zen/go/v1",
            default_headers={"x-opencode-session": "imp-sess"},
        )

    def test_scheduler_env_keys_includes_extra_headers(self):
        from openinvest.scheduler.lock import _JOB_ENV_KEYS

        assert "LLM_EXTRA_HEADERS" in _JOB_ENV_KEYS
