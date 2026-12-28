"""Anonymous Jawz MCP reads used by the Coordinator's optional macro context."""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

import pytest

from openinvest.services import jawz
from openinvest.services import market_cache


AS_OF = "2026-11-20"
HEALTH_DATE = "2026-12-02"
CALL_START = datetime(2026, 12, 2, 19, 38, tzinfo=UTC)


@pytest.fixture
def mcp(monkeypatch):
    dashboard = {
        "as_of": AS_OF, "as_of_requested": AS_OF, "generated_at": "2026-11-22T22:23:04.666Z",
        "algorithm_version": "2026-11-01", "compute_version": "read-v11-d4",
        "rules_note": "That day Jawz published regime RED (daily snapshot, taken 06:29 UTC).",
        "pending_blocks": [],
        "blocks": [
            {
                "key": "regime",
                "badge": {"value": "RED", "held_since": AS_OF, "held_since_is_floor": False},
                "rows": [
                    {"key": "money", "point_in_time": True,
                     "data": {"cadence": "weekly", "status": "ok"}},
                ],
            },
            {
                "key": "investment",
                "badge": {"value": "BOOMING", "held_since": "2026-08-05", "held_since_is_floor": True},
                "rows": [
                    {"key": "capex", "point_in_time": True,
                     "data": {"cadence": "quarterly", "status": "ok"}},
                    {"key": "chips", "point_in_time": False,
                     "data": {"cadence": "monthly", "status": "ok"}},
                ],
            },
        ],
    }
    health = {
        "as_of": HEALTH_DATE,
        "collector": {"status": "healthy", "last_refresh": "2026-12-02T06:29:26.210Z"},
        "sources": [{"source_id": "FRED: WALCL", "last_updated": HEALTH_DATE,
                     "latest_observation": "2026-11-25", "expected_cadence": "weekly"}],
        "curated_sources": [{"source_id": "PBoC", "last_updated": "2026-11-13T09:58:55.703+00:00",
                             "latest_observation": "2026-10-01", "expected_cadence": "monthly"}],
        "any_stale": False, "any_unavailable": False,
        "scope_note": "Current publisher freshness for ingested sources.",
    }
    responses = {
        name: {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": data}}
        for name, data in (("get_dashboard", dashboard), ("get_data_health", health))
    }
    requests = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (CALL_START + timedelta(seconds=len(requests))).astimezone(tz)

    class BoundedBody(BytesIO):
        def read(self, size=-1):
            assert size == jawz._MAX_RESPONSE_BYTES + 1
            return super().read(size)

    def open_request(handler, request):
        assert request.full_url == "https://jawz.ai/api/mcp"
        assert request.get_method() == "POST"
        assert not request.has_header("Authorization")
        packet = json.loads(request.data)
        assert set(packet) == {"jsonrpc", "id", "method", "params"}
        assert packet["jsonrpc"] == "2.0" and packet["method"] == "tools/call"
        requests.append(packet["params"])
        response = responses[packet["params"]["name"]]
        if isinstance(response, HTTPError):
            raise response
        body = BoundedBody(response if isinstance(response, bytes) else json.dumps(response).encode())
        result = addinfourl(body, {}, request.full_url, 200)
        result.msg = "OK"
        return result

    monkeypatch.setattr(jawz, "datetime", Clock)
    monkeypatch.setattr(HTTPSHandler, "https_open", open_request)
    return dashboard, health, responses, requests


def test_dated_macro_and_current_source_health_have_separate_clocks(mcp):
    dashboard, health, _, requests = mcp
    result = jawz.read_macro_context(AS_OF)
    assert requests == [
        {"name": "get_dashboard", "arguments": {"as_of": AS_OF}},
        {"name": "get_data_health", "arguments": {}},
    ]
    macro = result["dashboard"]
    assert macro["as_of"] == AS_OF and macro["cadence"] == "daily"
    for key in ("algorithm_version", "compute_version", "rules_note", "generated_at"):
        assert macro[key] == dashboard[key]
    assert datetime.fromisoformat(macro["retrieved_at_utc"]) == CALL_START + timedelta(seconds=1)
    assert macro["excluded_non_pit_cards"] == ["investment"]
    assert macro["cards"] == [{
        "key": "regime", "value": "RED", "held_since": AS_OF, "held_since_is_floor": False,
        "inputs": [{"key": "money", "status": "ok", "cadence": "weekly"}],
    }]
    current = result["data_health"]
    assert current["as_of"] == HEALTH_DATE
    assert datetime.fromisoformat(current["retrieved_at_utc"]) == CALL_START + timedelta(seconds=2)
    for key in ("collector", "sources", "curated_sources"):
        assert current[key] == health[key]
        assert key not in macro


def test_historical_hit_is_shared_and_keeps_retrieval_times(mcp, monkeypatch, tmp_path):
    _, _, _, requests = mcp
    monkeypatch.setattr(market_cache, "INVEST_ROOT", tmp_path / "tenant-a")
    first = jawz.read_macro_context(AS_OF)
    monkeypatch.setattr(market_cache, "INVEST_ROOT", tmp_path / "tenant-b")
    second = jawz.read_macro_context(AS_OF)
    assert first == second
    assert len(requests) == 2
    assert first["dashboard"]["retrieved_at_utc"] != first["data_health"]["retrieved_at_utc"]
    assert not (tmp_path / "tenant-a").exists() and not (tmp_path / "tenant-b").exists()


def test_concurrent_misses_only_read_jawz_once(mcp):
    *_, requests = mcp
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(jawz.read_macro_context, [AS_OF] * 4))
    assert all(result == results[0] for result in results)
    assert len(requests) == 2


def test_today_cache_is_rechecked_as_point_in_time_after_utc_midnight(mcp, monkeypatch):
    dashboard, _, _, requests = mcp
    dashboard["as_of"] = HEALTH_DATE
    dashboard.pop("as_of_requested")
    live = jawz.read_macro_context(HEALTH_DATE)
    assert jawz.read_macro_context(HEALTH_DATE) == live
    assert len(requests) == 2 and not live["dashboard"]["excluded_non_pit_cards"]

    previous_clock = jawz.datetime

    class Tomorrow(datetime):
        @classmethod
        def now(cls, tz=None):
            return previous_clock.now(tz) + timedelta(days=1)

    monkeypatch.setattr(jawz, "datetime", Tomorrow)
    dashboard["as_of_requested"] = HEALTH_DATE
    dated = jawz.read_macro_context(HEALTH_DATE)
    assert dated["dashboard"]["excluded_non_pit_cards"] == ["investment"]
    assert dated["dashboard"]["retrieved_at_utc"] != live["dashboard"]["retrieved_at_utc"]
    assert jawz.read_macro_context(HEALTH_DATE) == dated and len(requests) == 4


def test_today_accepts_live_dashboard_without_dated_read_fields(mcp):
    dashboard, _, _, _ = mcp
    dashboard["as_of"] = HEALTH_DATE
    dashboard["compute_version"] = "read-v11"
    del dashboard["as_of_requested"], dashboard["rules_note"]
    for block in dashboard["blocks"]:
        for row in block["rows"]:
            del row["point_in_time"]

    macro = jawz.read_macro_context(HEALTH_DATE)["dashboard"]
    assert macro["compute_version"] == "read-v11" and "rules_note" not in macro
    assert macro["excluded_non_pit_cards"] == []
    investment = next(card for card in macro["cards"] if card["key"] == "investment")
    assert investment["held_since"] == "2026-08-05" and investment["held_since_is_floor"] is True


@pytest.mark.parametrize(("key", "value"), [
    ("as_of", "2026-11-19"), ("pending_blocks", ["money"]), ("blocks", []),
])
def test_mismatched_or_incomplete_dashboard_raises(mcp, key, value):
    dashboard, _, _, _ = mcp
    dashboard[key] = value
    with pytest.raises(ValueError):
        jawz.read_macro_context(AS_OF)


@pytest.mark.parametrize("future", ["2099-11-20T00:00:00Z", "2026-12-02T19:43:02Z"])
def test_future_dashboard_is_rejected_before_health_read_and_not_cached(mcp, future):
    dashboard, _, _, requests = mcp
    dashboard["generated_at"] = future
    with pytest.raises(ValueError, match="generated_at"):
        jawz.read_macro_context(AS_OF)
    assert len(requests) == 1
    # A historical snapshot may be generated after its as_of date.
    dashboard["generated_at"] = "2026-12-03T03:43:02+08:00"  # second read + 5 minutes
    fresh = jawz.read_macro_context(AS_OF)
    assert fresh["dashboard"]["generated_at"] == dashboard["generated_at"]
    assert jawz.read_macro_context(AS_OF) == fresh
    assert len(requests) == 3


@pytest.mark.parametrize(("tool", "field", "duplicate"), [
    ("get_dashboard", b'"point_in_time": true', b'"point_in_time": false, "point_in_time": true'),
    ("get_data_health", b'"any_stale": false', b'"any_stale": true, "any_stale": false'),
])
def test_duplicate_json_fields_rejected_before_caching(mcp, tool, field, duplicate):
    _, _, responses, requests = mcp
    original = responses[tool]
    body = json.dumps(original).encode()
    assert field in body
    responses[tool] = body.replace(field, duplicate, 1)
    with pytest.raises(ValueError, match="duplicate"):
        jawz.read_macro_context(AS_OF)
    assert requests[-1]["name"] == tool

    responses[tool] = original
    requests.clear()
    fresh = jawz.read_macro_context(AS_OF)
    assert fresh["dashboard"]["cards"]
    assert jawz.read_macro_context(AS_OF) == fresh
    assert len(requests) == 2


@pytest.mark.parametrize("duplicate", ["block", "row"])
def test_conflicting_keys_are_rejected_before_health_read_and_not_cached(mcp, duplicate):
    dashboard, _, _, requests = mcp
    blocks = dashboard["blocks"]
    if duplicate == "block":
        items = blocks
        conflict = deepcopy(blocks[0])
        conflict["badge"]["value"] = "GREEN"
    else:
        items = blocks[0]["rows"]
        conflict = deepcopy(items[0])
        conflict["data"]["status"] = "unavailable"
    items.append(conflict)
    with pytest.raises(ValueError, match="duplicate"):
        jawz.read_macro_context(AS_OF)
    assert len(requests) == 1

    items.pop()
    fresh = jawz.read_macro_context(AS_OF)
    assert jawz.read_macro_context(AS_OF) == fresh
    assert len(requests) == 3


def test_input_keys_can_repeat_across_distinct_cards(mcp):
    dashboard, _, _, _ = mcp
    blocks = dashboard["blocks"]
    blocks[1]["rows"] = deepcopy(blocks[0]["rows"])
    cards = jawz.read_macro_context(AS_OF)["dashboard"]["cards"]
    assert [card["inputs"][0]["key"] for card in cards] == ["money", "money"]


def test_health_clock_skew_uses_health_retrieval_and_respects_offsets(mcp):
    _, health, _, _ = mcp
    # Exactly five minutes after the second response, one second too late for the first.
    health["collector"]["last_refresh"] = "2026-12-03T03:43:02+08:00"
    health["sources"][0]["last_updated"] = None
    health["curated_sources"][0]["latest_observation"] = None
    result = jawz.read_macro_context(AS_OF)
    assert result["data_health"]["collector"] == health["collector"]


def test_reject_held_since_after_dashboard_date(mcp):
    dashboard, _, _, _ = mcp
    dashboard["blocks"][0]["badge"]["held_since"] = "2026-11-21"
    with pytest.raises(ValueError, match="held_since"):
        jawz.read_macro_context(AS_OF)


@pytest.mark.parametrize("key", ["algorithm_version", "compute_version", "rules_note"])
def test_missing_dated_metadata_raises(mcp, key):
    dashboard, _, _, _ = mcp
    del dashboard[key]
    with pytest.raises((ValueError, KeyError)):
        jawz.read_macro_context(AS_OF)


@pytest.mark.parametrize("tool", ["get_dashboard", "get_data_health"])
@pytest.mark.parametrize("error", ["jsonrpc", "tool", "missing_structured", "http"])
def test_remote_read_failure_raises_without_returning_a_partial_brief(mcp, tool, error):
    _, _, responses, _ = mcp
    if error == "http":
        responses[tool] = HTTPError(jawz.ENDPOINT, 429, "Too Many Requests", {}, None)
        expected = HTTPError
    elif error == "jsonrpc":
        responses[tool] = {"jsonrpc": "2.0", "id": 1,
                           "error": {"code": -32602, "message": "Invalid parameters"}}
        expected = ValueError
    elif error == "tool":
        responses[tool]["result"] = {
            "isError": True, "content": [{"type": "text", "text": "Source unavailable"}],
        }
        expected = ValueError
    else:
        responses[tool]["result"] = {"content": [{"type": "text", "text": "No structured data"}]}
        expected = (ValueError, KeyError)
    with pytest.raises(expected):
        jawz.read_macro_context(AS_OF)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_is_rejected_without_reading_body_or_following_location(monkeypatch, code):
    class RedirectBody(BytesIO):
        def read(self, size=-1):
            pytest.fail(f"read({size}) on redirect body")

    body = RedirectBody(b"x" * (jawz._MAX_RESPONSE_BYTES + 2))

    def redirect(handler, request):
        assert request.full_url == jawz.ENDPOINT
        response = addinfourl(body, {"location": "https://example.invalid/next"}, request.full_url, code)
        response.msg = "Found"
        return response

    # Exercise urllib's actual redirect handling, replacing only the HTTPS transport.
    monkeypatch.setattr(HTTPSHandler, "https_open", redirect)
    with pytest.raises(HTTPError) as error:
        jawz._read("get_dashboard", {"as_of": AS_OF})
    assert error.value.code == code
    assert body.closed


@pytest.mark.parametrize("tool", ["get_dashboard", "get_data_health"])
def test_bounded_read_rejects_oversized_packet_before_parsing_or_caching(mcp, tool):
    _, _, responses, requests = mcp
    responses[tool]["unused"] = "x" * jawz._MAX_RESPONSE_BYTES
    with pytest.raises(ValueError, match="too large"):
        jawz.read_macro_context(AS_OF)
    del responses[tool]["unused"]
    requests.clear()
    assert jawz.read_macro_context(AS_OF)["dashboard"]["cards"]
    assert len(requests) == 2


@pytest.mark.parametrize(("path", "bad"), [
    (("get_dashboard", "id"), True),
    (("get_dashboard", "jsonrpc"), "1.0"),
    (("get_data_health", "result", "isError"), 0),
    (("get_data_health", "result", "structuredContent"), []),
    (("dashboard", "as_of_requested"), "2026-11-19"),
    (("dashboard", "generated_at"), "not-a-timestamp"),
    (("dashboard", "blocks", 0, "badge", "value"), {"unexpected": "object"}),
    (("dashboard", "blocks", 0, "badge", "held_since_is_floor"), 1),
    (("dashboard", "blocks", 0, "rows", 0, "data", "status"), "ok\n### Section"),
    (("dashboard", "blocks", 0, "rows", 0, "key"), "x" * 257),
    (("dashboard", "rules_note"), "x" * 4097),
    (("health", "as_of"), "2099-12-31"),
    (("health", "collector", "last_refresh"), "2026-12-02T19:43:03Z"),
    (("health", "sources", 0, "last_updated"), "2026-12-03"),
    (("health", "sources", 0, "latest_observation"), "2026-12-03"),
    (("health", "curated_sources", 0, "last_updated"), "2026-12-02T15:43:03-04:00"),
    (("health", "curated_sources", 0, "latest_observation"), "2026-12-03"),
    (("health", "collector", "status"), None),
    (("health", "sources", 0, "last_updated"), "2026-02-30"),
    (("health", "curated_sources", 0, "source_id"), {}),
    (("health", "any_stale"), "false"),
    (("health", "scope_note"), ["untrusted"]),
])
def test_invalid_fields_never_enter_the_cache(mcp, monkeypatch, path, bad):
    dashboard, health, responses, requests = mcp
    obj = {"dashboard": dashboard, "health": health, **responses}
    for key in path[:-1]:
        obj = obj[key]
    with monkeypatch.context() as patch:
        patch.setitem(obj, path[-1], bad)
        with pytest.raises(ValueError):
            jawz.read_macro_context(AS_OF)
    requests.clear()
    assert jawz.read_macro_context(AS_OF)["dashboard"]["cards"]
    assert len(requests) == 2


@pytest.mark.parametrize("revision", ["", "validated-v1", "validated-v2", "validated-v3"])
def test_unvalidated_old_cache_is_ignored_and_health_extensions_are_not_persisted(mcp, revision):
    _, health, _, requests = mcp
    market_cache.MarketCache().put("jawz", AS_OF, {"legacy": True}, revision=revision, at=CALL_START)
    health["collector"]["last_refresh"] = None
    health["sources"][0]["extra"] = {"unexpected": "value"}
    health["collector"]["extra"] = "unrelated"
    fresh = jawz.read_macro_context(AS_OF)
    cached = jawz.read_macro_context(AS_OF)
    assert len(requests) == 2 and cached == fresh
    assert cached["data_health"]["collector"] == {"status": "healthy", "last_refresh": None}
    assert "extra" not in cached["data_health"]["sources"][0]
