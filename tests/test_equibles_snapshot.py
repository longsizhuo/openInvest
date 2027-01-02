"""Synthetic Equibles MCP calls. No user credentials or account data."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from threading import Barrier

import pytest
import requests

from openinvest.services import equibles_snapshot as reader
from openinvest.utils import equibles, live_sources

NOW = datetime(2027, 1, 1, 8, tzinfo=UTC)
INCOME = """Income Statement for {mic} (Example) — FY2026 H1:
| Line Item | Value | Unit | Basis | Period Start | Period End | Form | Filed |
|---|---|---|---|---|---|---|---|
| Revenue | 1,200 | CNY | Reported | 2026-01-01 | 2026-06-30 | Interim | 2026-08-12 |
| Net Income | -100 | CNY | Reported | 2026-01-01 | 2026-06-30 | Interim | 2026-08-12 |

Never leak the provider note or keys!
"""
PRICES = """Daily prices for {mic} (Example), quoted in HKD:
| Date | Open | High | Low | Close | Volume | Raw Close |
|---|---|---|---|---|---|---|
| 2026-12-31 | 10 | 12 | 8 | 11 | 50 | — |
| 2027-01-01 | 12 | 16 | 11 | 14 | 10 | — |
"""


@pytest.fixture
def gateway(monkeypatch):
    calls = []
    monkeypatch.setenv("EQUIBLES_API_KEY", "unused-local-key")
    monkeypatch.setattr(reader, "utc_now", lambda: NOW)
    monkeypatch.setattr(equibles, "MarketCache", lambda: pytest.fail("OAuth must never open a shared cache"))

    def post(url, *, json, headers, timeout, allow_redirects, stream):
        assert url == equibles.MCP_URL and timeout == (2, 2) and not allow_redirects and stream
        method, args = json["params"]["name"], json["params"]["arguments"]
        calls.append((method, args, headers["Authorization"]))
        text = INCOME if method == "GetFinancialStatement" else PRICES
        return response(text.format(mic=args["ticker"]), remaining=100-len(calls))

    monkeypatch.setattr(equibles.requests, "post", post)
    return calls


def response(text, *, status=200, remaining=95):
    r = requests.Response()
    r.status_code = status
    if remaining is not None:
        r.headers.update({"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": str(remaining),
                          "X-RateLimit-Reset": "1800000000"})
    packet = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}
    r.raw = BytesIO(json.dumps(packet).encode())
    return r


def summary(token="user-a"):
    return reader.fetch_summary("0700.HK", token, usage={})


def test_only_two_reads_with_personal_oauth_and_no_cross_user_cache(gateway):
    usage = {"http_status": 401}
    item = reader.fetch_summary("0700.HK", "user-a", usage=usage)
    assert gateway == [
        ("GetFinancialStatement", {"ticker": "XHKG:00700", "statement": "income"}, "Bearer user-a"),
        ("GetStockPrices", {"ticker": "XHKG:00700", "startDate": "2026-12-18", "maxResults": 15}, "Bearer user-a"),
    ]
    assert usage == {"limit": 100, "remaining": 98, "reset": 1800000000}
    assert item["income"]["revenue"] == 1200 and item["income"]["net_income"] == -100
    assert item["income"]["filed_date"] == "2026-08-12" and item["income"]["currency"] == "CNY"
    assert item["daily_close"] == {"currency": "HKD", "close": 11, "session_date": "2026-12-31"}
    assert item["attribution"] == equibles.ATTRIBUTION and "Research only" in item["usage"]
    assert not any(s in json.dumps(item) for s in ("provider note", "user-a", "remaining", "Volume"))
    assert reader.snapshot_for("0700.HK") is None
    assert summary("user-b") == item
    assert [call[2] for call in gateway[2:]] == ["Bearer user-b", "Bearer user-b"]


@pytest.mark.parametrize("symbol", ["11111.SS", "１２３４.HK", "AAPL", "XL:FOO", "../0700.HK", "0700.HK\n", None])
def test_no_arbitrary_listing(gateway, symbol):
    assert reader.listing(symbol) is None
    assert reader.fetch_summary(symbol, "user-a", usage={}) is None
    assert reader.snapshot_for(symbol) is None and not gateway


@pytest.mark.parametrize("token", ["", None, "Bearer user", "x\r\nY:z", "x"*8193])
def test_no_fallback_to_process_key(gateway, token):
    assert summary(token) is None and not gateway


def test_bound_summary_matches_only_its_listing_and_never_reads_or_persists_prices(gateway, monkeypatch):
    payload = summary()
    monkeypatch.setenv("INVEST_HOSTED_WORKER", "1")
    assert summary() is None
    assert reader.live_summary("0700.HK") is None
    with reader.use_summary(payload):
        assert reader.snapshot_for("00700.hk") == payload
        assert reader.snapshot_for("0005.HK") is None
        assert equibles.ATTRIBUTION in equibles.build_fundamentals_brief("0700.HK")
        assert equibles.build_fundamentals_brief("0005.HK") == ""
        assert equibles.fetch_daily_prices("0700.HK", "2026-12-01") is None
        assert summary() is None
        with pytest.raises(RuntimeError, match="disabled"):
            equibles.call_tool("GetStockPrices", {}, "synthetic")
    assert reader.snapshot_for("0700.HK") is None and len(gateway) == 2


def test_nested_bindings_expire_even_in_copied_contexts_and_on_error(gateway):
    payload = summary()
    with reader.use_summary(payload):
        copied = copy_context()
        payload["income"]["revenue"] = -1
        reader.snapshot_for("0700.HK")["income"]["revenue"] = -2
        with pytest.raises(ValueError, match="test"):
            with reader.use_summary(None):
                assert reader.live_summary("0700.HK") is None
                assert equibles.build_fundamentals_brief("0700.HK") == ""
                raise ValueError("test")
        assert reader.snapshot_for("0700.HK")["income"]["revenue"] == 1200
    assert copied.run(reader.snapshot_for, "0700.HK") is None
    assert len(gateway) == 2


def test_parallel_requests_have_disjoint_payloads(gateway):
    payload = summary()
    gate = Barrier(2)

    def read(revenue):
        with reader.use_summary({**payload, "income": {**payload["income"], "revenue": revenue}}):
            gate.wait(timeout=5)
            return reader.snapshot_for("0700.HK")["income"]["revenue"]

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(read, [100, 200])) == [100, 200]
    assert reader.snapshot_for("0700.HK") is None


@pytest.mark.parametrize("change", [
    {"ticker": "XHKG:00005"}, {"note": "UNTRUSTED"}, {"attribution": "UNTRUSTED"}, {"usage": "UNTRUSTED"},
    {"retrieved_at_utc": (NOW + timedelta(seconds=1)).isoformat()},
    {"retrieved_at_utc": (NOW - timedelta(minutes=5)).isoformat()}, {"retrieved_at_utc": NOW.timestamp()},
    {"income": {"revenue": float("nan")}}, {"ticker": "a"*5000}, {"ticker": None},
    {"daily_close": {"session_date": "2027-01-01", "currency": "HKD", "close": 4}},
    {"daily_close": {"session_date": "2026-12-31", "currency": "CNY", "close": 4}},
])
def test_invalid_payload_cannot_fall_through_to_outer_user_or_personal_key(gateway, change):
    payload = summary()
    with reader.use_summary(payload):
        with reader.use_summary({**payload, **change}):
            assert reader.live_summary("0700.HK") is None
            assert equibles.build_fundamentals_brief("0700.HK") == ""
    assert len(gateway) == 2


@pytest.mark.parametrize("text", [
    INCOME.replace("-100", "1,2"),
    INCOME.replace("CNY", "USD", 1),
    INCOME.replace("Net Income", "Revenue"),
    INCOME.replace("Reported", "UNKNOWN"),
    INCOME.replace("2026-08-12", "2025-08-12"),
    INCOME.replace("2026-08-12", "2028-08-12"),
    INCOME.replace("{mic}", "XHKG:01234"),
    INCOME.replace("|---|---", "|XX|---"),
])
def test_reject_bad_income_while_still_serving_close(gateway, monkeypatch, text):
    def fake(name, args, key, **kwargs):
        return (text if name == "GetFinancialStatement" else PRICES).format(mic=args["ticker"])

    monkeypatch.setattr(equibles, "call_tool", fake)
    result = summary()
    assert "income" not in result and result["daily_close"]["close"] == 11


@pytest.mark.parametrize("text", [
    PRICES.replace("HKD", "CNY"), PRICES.replace("2027-01-01", "2026-12-31"),
    PRICES.replace("2027-01-01", "2027-01-02"), PRICES.replace("2026-12-31", "2026-10-01"),
    PRICES.replace(" | 11 | 50", " | 0 | 50"), PRICES.replace("{mic}", "XHKG:00005"),
])
def test_reject_bad_close_preserves_income(gateway, monkeypatch, text):
    def fake(name, args, key, **kwargs):
        return (INCOME if name == "GetFinancialStatement" else text).format(mic=args["ticker"])

    monkeypatch.setattr(equibles, "call_tool", fake)
    result = summary()
    assert "daily_close" not in result and result["income"]["revenue"] == 1200


@pytest.mark.parametrize("status", [401, 403, 429])
@pytest.mark.parametrize("failure_number", [1, 2])
def test_auth_and_rate_errors_stop_immediately_and_clear_stale_quota(gateway, monkeypatch, status, failure_number):
    def fetch(url, **kwargs):
        gateway.append(1)
        if len(gateway) == failure_number:
            return response("sensitive failure", status=status, remaining=None)
        return response(INCOME.format(mic="XHKG:00700"))

    monkeypatch.setattr(equibles.requests, "post", fetch)
    usage = {}
    result = reader.fetch_summary("0700.HK", "user-a", usage=usage)
    assert len(gateway) == failure_number
    assert bool(result) == (failure_number == 2)
    assert usage == {"http_status": status}


def test_zero_remaining_skips_second_request(gateway, monkeypatch):
    def fetch(url, **kwargs):
        gateway.append(1)
        return response(INCOME.format(mic="XHKG:00700"), remaining=0)

    monkeypatch.setattr(equibles.requests, "post", fetch)
    usage = {}
    assert reader.fetch_summary("0700.HK", "user-a", usage=usage)["income"]["revenue"] == 1200
    assert len(gateway) == 1 and usage["remaining"] == 0


def test_failure_does_not_leak_token_or_prevent_second_read(gateway, monkeypatch, caplog):
    def fetch(url, **kwargs):
        gateway.append(1)
        if len(gateway) == 1:
            raise requests.Timeout("test user-a")
        return response(PRICES.format(mic="XHKG:00700"))

    monkeypatch.setattr(equibles.requests, "post", fetch)
    assert summary()["daily_close"]["close"] == 11
    assert len(gateway) == 2 and "user-a" not in caplog.text


def test_slow_first_read_does_not_start_second(gateway, monkeypatch):
    ticks = iter([0, 0, 5])
    monkeypatch.setattr(reader, "monotonic", lambda: next(ticks))
    assert summary()["income"]["revenue"] == 1200 and len(gateway) == 1


def test_live_prices_cli_personal_key_and_worker_committee(gateway, monkeypatch):
    from openinvest.connectors import mcp_server
    from openinvest.core.runner.loaders import load_valuation_brief
    from openinvest.services import jawz
    from openinvest.cli import build_parser

    monkeypatch.setattr("openinvest.utils.gold_price.get_gold_snapshot", lambda **kw: None)
    monkeypatch.setattr("openinvest.services.skill_views._safe_close", lambda symbol: None)
    monkeypatch.setattr("openinvest.utils.valuation.build_valuation_brief", lambda *args: "")
    monkeypatch.setattr(jawz, "current_macro_summary", lambda: {"cards": [{"key": "money"}]})
    printed = []
    monkeypatch.setattr("openinvest.skill_cmds.analysis_cmds._print_json", printed.append)
    args = build_parser().parse_args(["live_prices", "--symbol", "0700.HK"])
    args.func(args)
    assert printed[0]["equibles"]["ticker"] == "XHKG:00700"
    assert [call[2] for call in gateway] == ["Bearer unused-local-key"]*2
    projection = summary()
    monkeypatch.setenv("INVEST_HOSTED_WORKER", "1")
    with reader.use_summary(projection):
        view = mcp_server.live_prices(args.symbol)
        assert view["jawz"]["cards"][0]["key"] == "money"
        assert "equibles" not in mcp_server.live_prices()
        assert mcp_server.live_prices("AAPL")["equibles"] == {"status": "unavailable"}
        assert view["equibles"]["attribution"] in load_valuation_brief(args.symbol)
    assert len(gateway) == 4


def test_provider_outages_do_not_hide_the_other_source(gateway, monkeypatch):
    from openinvest.core.runner.loaders import load_valuation_brief

    def unavailable(*args):
        raise requests.Timeout()

    with reader.use_summary(summary()):
        monkeypatch.setattr("openinvest.utils.valuation.build_valuation_brief", unavailable)
        assert equibles.ATTRIBUTION in load_valuation_brief("0700.HK")
        monkeypatch.setattr("openinvest.utils.valuation.build_valuation_brief", lambda *args: "VALUATION")
        monkeypatch.setattr(equibles, "build_fundamentals_brief", unavailable)
        assert load_valuation_brief("0700.HK") == "VALUATION"


def test_replay_environment_rejects_reads_even_with_binding_and_key(gateway, monkeypatch):
    @live_sources.isolate_replay
    def run(**kwargs):
        assert live_sources.is_replay()
        assert reader.snapshot_for("0700.HK") is None
        assert summary() is None
        assert equibles.build_fundamentals_brief("0700.HK") == ""
        assert equibles.fetch_daily_prices("0700.HK", "2026-12-31") is None

    with reader.use_summary(summary()):
        for arg in ("event_as_of", "research_as_of", "jawz_as_of", "_event_as_of"):
            run(**{arg: NOW})
            assert not live_sources.is_replay()
        assert reader.snapshot_for("0700.HK")
        monkeypatch.setenv("OPENINVEST_BACKTEST_ROOT", "")
        run()
    run()
    assert len(gateway) == 2


def test_replay_reaches_nested_role_threads(monkeypatch):
    from openinvest.core.committee import agent_io
    monkeypatch.setattr(agent_io, "_ask", lambda *_: live_sources.is_replay())

    @live_sources.isolate_replay
    def debate(**kwargs):
        return agent_io._parallel_ask([(None, ""), (None, "")])

    assert debate(event_as_of=NOW) == [True, True]
    assert debate() == [False, False]
