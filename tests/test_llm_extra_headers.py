"""Tests for LLM_EXTRA_HEADERS parsing and propagation across OpenAI clients (#580)."""
from __future__ import annotations

import json
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest
import requests

from openinvest.services.skill_views import build_doctor_view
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
            json.dumps({"x-opencode-session": "sess-01", "X-Tenant-ID": "team\tblue"}),
        )
        assert get_llm_extra_headers() == {
            "x-opencode-session": "sess-01",
            "X-Tenant-ID": "team\tblue",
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
            {" X-Token": "v"},
            {"X-Token ": "v"},
            {"X:Token": "v"},
            {"X(Token)": "v"},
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

    @pytest.mark.parametrize("duplicate_name", ["X-Token", "x-token"])
    def test_duplicate_header_names_raise(self, duplicate_name):
        raw = f'{{"X-Token":"first-secret","{duplicate_name}":"second-secret"}}'
        with pytest.raises(ValueError, match="重复") as exc_info:
            get_llm_extra_headers(raw)
        assert "first-secret" not in str(exc_info.value)
        assert "second-secret" not in str(exc_info.value)

    @pytest.mark.parametrize("name", [
        "AuThOrIzAtIoN", "HOST", "Content-Length", "Transfer-Encoding",
        "Connection", "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization",
        "TE", "Trailer", "Upgrade",
    ])
    def test_reserved_header_names_raise(self, name):
        with pytest.raises(ValueError, match="不允许设置") as exc_info:
            get_llm_extra_headers(json.dumps({name: "reserved-secret"}))
        assert "reserved-secret" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "template",
        [" {}", "{} ", "\t{}", "{}\t", "{}\rvalue", "{}\nvalue", "{}\x00value", "{}\x01value", "{}\x7fvalue"],
    )
    def test_invalid_header_values_raise_without_leaking(self, template):
        secret = "private-header-value"
        with pytest.raises(ValueError, match="首尾空白或控制字符") as exc_info:
            get_llm_extra_headers(json.dumps({"X-Token": template.format(secret)}))
        assert secret not in str(exc_info.value)


class TestOpenAIClientKwargs:
    @pytest.mark.parametrize("raw", [None, "", "  ", "{}"])
    def test_omits_header_options_when_empty(self, monkeypatch, raw):
        if raw is None:
            monkeypatch.delenv("LLM_EXTRA_HEADERS", raising=False)
        else:
            monkeypatch.setenv("LLM_EXTRA_HEADERS", raw)
        kw = openai_client_kwargs("sk-test", "https://example.com/v1", max_retries=0)
        assert kw == {
            "api_key": "sk-test",
            "base_url": "https://example.com/v1",
            "max_retries": 0,
        }

    def test_attaches_default_headers_from_env(self, monkeypatch):
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-opencode-session": "s-42"}')
        kw = openai_client_kwargs("sk-test", "https://opencode.ai/zen/go/v1")
        with kw["http_client"]:
            assert kw["default_headers"] == {"x-opencode-session": "s-42"}

    def test_merges_explicit_default_headers(self, monkeypatch):
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"x-a": "1", "x-b": "2"}')
        kw = openai_client_kwargs(
            "sk-test",
            "https://example.com/v1",
            default_headers={"X-B": "override", "x-c": "3"},
        )
        with kw["http_client"]:
            assert kw["default_headers"] == {"x-a": "1", "X-B": "override", "x-c": "3"}

    @pytest.mark.parametrize("target", [
        "http://other.example/redirected",
        "http://llm.example:8080/redirected",
        "https://llm.example/redirected",
    ])
    def test_strips_credentials_on_cross_origin_redirect(self, monkeypatch, target):
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"X-Session": "sdk-secret"}')
        seen = []

        def respond(request):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(307, headers={"Location": "http://llm.example:80/next"})
            if len(seen) == 2:
                return httpx.Response(307, headers={"Location": target})
            return httpx.Response(200, json={"object": "list", "data": []})

        monkeypatch.setattr(
            openai, "DefaultHttpxClient",
            partial(openai.DefaultHttpxClient, transport=httpx.MockTransport(respond)),
        )
        kwargs = openai_client_kwargs("sk-test", "http://llm.example/v1", max_retries=0)
        with openai.OpenAI(**kwargs) as client:
            client.models.list()

        initial, same_origin, cross_origin = seen
        for request in (initial, same_origin):
            assert request.headers["x-session"] == "sdk-secret"
            assert request.headers["authorization"] == "Bearer sk-test"
        assert str(cross_origin.url) == target
        assert "x-session" not in cross_origin.headers
        assert "authorization" not in cross_origin.headers


class TestDoctor:
    @pytest.fixture(autouse=True)
    def llm_config(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "doctor-api-key")
        monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
        monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"X-Session": "doctor-header-secret"}')

    def test_blocks_cross_origin_redirect(self, tmp_path, monkeypatch):
        seen = []

        def respond(_adapter, request, **kwargs):
            seen.append(request)
            response = requests.Response()
            response.url = request.url
            response.request = request
            response.raw = BytesIO()
            if len(seen) == 1:
                response.status_code = 302
                response.headers["Location"] = "https://other.example/models"
            else:
                response.status_code = 200
            return response

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", respond)
        view = build_doctor_view(tmp_path)
        check = next(check for check in view["checks"] if check["name"] == "llm_reachable")

        (initial,) = seen
        assert initial.url == "https://llm.example/v1/models"
        assert initial.headers["x-session"] == "doctor-header-secret"
        assert initial.headers["authorization"] == "Bearer doctor-api-key"
        assert check["status"] == "optional_for_coordinator"
        assert "302" in check["detail"]

    @pytest.mark.parametrize("error_type", [
        ValueError, requests.exceptions.InvalidHeader, requests.exceptions.ConnectionError,
    ])
    def test_does_not_expose_request_exception_details(self, tmp_path, error_type):
        error = error_type("doctor-header-secret and doctor-api-key")
        with patch("requests.get", side_effect=error) as get:
            view = build_doctor_view(tmp_path)

        get.assert_called_once()
        check = next(check for check in view["checks"] if check["name"] == "llm_reachable")
        assert check["status"] == "optional_for_coordinator"
        assert "doctor-header-secret" not in check["detail"]
        assert "doctor-api-key" not in check["detail"]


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

        with patch("openinvest.capabilities.sdk_agent.OpenAI", _FakeOpenAI):
            SDKAgent(system_prompt="hi")

        assert captured["api_key"] == "sk-test"
        assert captured["base_url"] == "https://opencode.ai/zen/go/v1"
        assert captured["max_retries"] == 0
        with captured["http_client"]:
            assert captured["default_headers"] == {"x-opencode-session": "sdk-sess"}

    def test_event_normalizer_passes_extra_headers(self, monkeypatch):
        from openinvest.services.event_normalizer import _call_flash_batch
        from openinvest.services.news_sources import RawNewsItem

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
            _call_flash_batch(
                [item],
                start_idx=0,
                api_key="sk-test",
                base_url="https://opencode.ai/zen/go/v1",
                model="test-model",
            )
        with mock_cls.call_args.kwargs["http_client"] as http_client:
            mock_cls.assert_called_once_with(
                api_key="sk-test",
                base_url="https://opencode.ai/zen/go/v1",
                default_headers={"x-opencode-session": "ev-sess"},
                http_client=http_client,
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
        http_client = mock_cls.call_args.kwargs["http_client"]
        assert http_client.is_closed
        assert not http_client.follow_redirects
        mock_cls.assert_called_once_with(
            api_key="sk-test",
            base_url="https://opencode.ai/zen/go/v1",
            default_headers={"x-opencode-session": "imp-sess"},
            http_client=http_client,
        )

    def test_scheduler_env_keys_includes_extra_headers(self):
        from openinvest.scheduler.lock import _JOB_ENV_KEYS

        assert "LLM_EXTRA_HEADERS" in _JOB_ENV_KEYS
