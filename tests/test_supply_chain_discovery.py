"""Offline SEC discovery, point-in-time evidence and entry-point contracts."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from threading import Event
from time import monotonic

import pytest
import requests
import yfinance

from openinvest.core import memory_store
from openinvest.services import market_cache
from openinvest.services import supply_chain_discovery as discovery
from openinvest.utils.read_only import ReadOnlyWalUnavailable

THEME = "800G optical transceiver"
NOW = datetime(2025, 10, 10, 15, 30, tzinfo=UTC)
CONTACT_DOMAIN = "issue641-edgar-fixture.dev"
SEC_AGENT = f"DiscoveryTests/1.0 filings+offline@{CONTACT_DOMAIN}"


def _hit(cik, *, day="2025-10-03", form="10-K", score=10.0, serial=1, label=None):
    accession = f"{cik or 100:010d}-25-{serial:06d}"
    return {
        "_id": f"{accession}:report.htm",
        "_score": score,
        "_source": {
            "adsh": accession, "ciks": [f"{cik:010d}"] if cik else [],
            "display_names": [label] if label else [], "file_date": day, "form": form,
        },
    }


def _search_page(*hits, total=None):
    return {"hits": {"total": {"value": len(hits) if total is None else total, "relation": "eq"},
                     "hits": hits}}


def _directory(*rows):
    return {i: {"cik_str": cik, "ticker": symbol, "title": title}
            for i, (cik, symbol, title) in enumerate(rows)}


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    def unexpected_network(*args, **kwargs):
        pytest.fail("unexpected HTTP or market lookup during offline test")

    monkeypatch.setattr(requests.Session, "request", unexpected_network)
    monkeypatch.setattr(yfinance.Ticker, "get_info", unexpected_network)
    monkeypatch.setattr(discovery, "INVEST_ROOT", tmp_path)
    monkeypatch.setattr(market_cache, "INVEST_ROOT", tmp_path)
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setattr(discovery, "utc_now", lambda: NOW)
    monkeypatch.setattr(discovery, "_SEC_PACER", discovery._SecPacer())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", SEC_AGENT)
    monkeypatch.delenv("OPENINVEST_SHARED_CACHE_DIR", raising=False)


@pytest.fixture
def sec(monkeypatch):
    responses = {discovery._EFTS_URL: [], discovery._TICKERS_URL: []}
    calls = []

    def fake_get(session, url, **kwargs):
        calls.append((url, kwargs, dict(session.headers)))
        item = responses[url].pop(0)
        if isinstance(item, requests.RequestException):
            raise item
        status, content, headers = item if isinstance(item, tuple) else (200, item, {})
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = content if isinstance(content, bytes) else json.dumps(content).encode("utf-8")
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "get", fake_get)
    return responses, calls


def _seed_watchlist():
    store = memory_store.MemoryStore()
    store.write("user", "profile", {}, "")
    store.write("strategy", "strategy", {"target_assets": [{"symbol": " wAtCh "}]}, "")
    store.write("portfolio", "state", {"holdings": [{"symbol": "HELD.B", "units": 10}]}, "")


def _seed_directory(*rows, at=datetime(2025, 10, 2, 12, tzinfo=UTC)):
    market_cache.MarketCache().put(
        discovery._DIRECTORY_SOURCE, "us", _directory(*rows), scope=at.isoformat(timespec="microseconds"), at=at,
    )


def test_sec_filing_cik_and_name_resolution_watchlist_and_evidence(sec, tmp_path, monkeypatch):
    _seed_watchlist()
    monkeypatch.setenv("OPENINVEST_SHARED_CACHE_DIR", str(tmp_path / "shared"))
    responses, calls = sec
    strongest = _hit(103, day="2025-10-03", form="8-K", score=9, serial=2)
    strongest["highlight"] = {"doc_text": ["  Sole supplier of <em>800G</em> optics &amp; connectors. "]}
    by_name = _hit(None, form="10-Q", score=8, label="Delta Networks (DELT)")
    by_name["_id"] = f'{by_name["_source"]["adsh"]}:../unexpected.htm'
    page = _search_page(
        _hit(101, score=51), _hit(102, score=50), _hit(103, day="2025-10-04", score=49),
        _hit(104, form="10-K/A", score=48), _hit(104, form="S-1", score=47),
        _hit(103, day="2025-02-30", score=46), _hit(103, day="2025-09-01", score=4),
        strongest, by_name, _hit(None, score=7, label="Duplicate Names"),
        _hit(None, score=3, label="Echo Fiber (ECHO) (CIK 0000000105)"),
    )
    responses[discovery._EFTS_URL].extend([page, page])
    observed = datetime(2025, 10, 4, 2, tzinfo=UTC)
    _seed_directory(
        (101, "HELD-A", "Holding Corp"), (101, "HELD-B", "Holding Corp"),
        (102, "WATCH", "Watch Corp"), (103, "OPT", "Optics Corp"), (104, "DELT", "Delta Networks"),
        (105, "ECHO", "Echo Fiber"), (106, "DUPE", "Duplicate Names"), (107, "DUPF", "Duplicate Names"),
        at=observed,
    )

    result = discovery.discover_supply_chain(THEME, as_of="2025-10-03")
    assert not result["watchlist_excluded"]
    assert result["watchlist_status"] == "unavailable_as_of"
    assert result["filing_cutoff_date"] == "2025-10-03"
    assert [row["symbol"] for row in result["candidates"]] == ["HELD-A", "WATCH", "OPT", "DELT", "ECHO"]
    optics, delta, echo = result["candidates"][2:]
    assert optics["cik"] == "0000000103"
    assert optics["filing_date"] == "2025-10-03"
    assert optics["form"] == "8-K"
    assert optics["filing_url"] == "https://www.sec.gov/Archives/edgar/data/103/000000010325000002/report.htm"
    assert optics["discovered_at"] == NOW.isoformat()
    assert optics["evidence_snippet"] == "Sole supplier of 800G optics & connectors."
    assert optics["evidence_kind"] == "sec_highlight"
    assert delta["filing_url"].endswith("/0000000100-25-000001-index.htm")
    assert delta["cik"] == "0000000104"
    assert echo["cik"] == "0000000105"
    assert "SEC full-text match" in delta["evidence_snippet"]
    assert result["ticker_directory"]["observed_at"] == observed.isoformat()
    assert result["ticker_directory"]["observed_after_as_of"] is False
    assert discovery._error("sec_efts", "malformed_hits", count=1) in result["errors"]
    assert result["committee_handoff"]["tools"] == ["prepare_committee", "run_committee"]
    assert "track_asset" in result["committee_handoff"]["instructions"]

    url, args, headers = calls[0]
    assert url == discovery._EFTS_URL
    assert args["params"]["q"] == THEME and args["params"]["enddt"] == "2025-10-03"
    assert args["params"]["forms"] == "10-K,10-Q,8-K"
    assert headers["User-Agent"] == SEC_AGENT
    assert args["allow_redirects"] is False
    assert all(timeout > 0 for timeout in args["timeout"])

    assert result["audit_snapshot_status"] == "stored"
    audit = market_cache.MarketCache(path=tmp_path / "db" / "supply-chain-discovery.sqlite3")
    snapshot = audit.get(discovery._AUDIT_SOURCE, result["audit_snapshot_id"], at=NOW)
    assert snapshot["candidates"] == result["candidates"]
    assert snapshot["watchlist_status"] == "unavailable_as_of"
    assert snapshot["watchlist_excluded"] is False
    assert snapshot["discovered_at"] == result["discovered_at"]
    assert market_cache.MarketCache().get(discovery._AUDIT_SOURCE, result["audit_snapshot_id"], at=NOW) is None

    included = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-03")
    assert included["candidates"] == result["candidates"]
    assert not any(e["source"] == "watchlist" for e in included["errors"])
    assert included["watchlist_excluded"] is False and included["watchlist_status"] == "disabled"
    assert included["ticker_directory"]["status"] == "cached"
    assert [url for url, *_ in calls] == [discovery._EFTS_URL, discovery._EFTS_URL]


@pytest.mark.parametrize("cutoff", ["2025-10-03", "2025-10-04T12:00:00-04:00"])
def test_historical_candidates_ignore_later_holdings_and_targets(sec, cutoff, monkeypatch):
    responses, _ = sec
    _seed_directory((101, "HELD-B", "Holding Corp"), (102, "WATCH", "Watch Corp"), (103, "OPT", "Optics Corp"))
    page = _search_page(_hit(101, score=50), _hit(102, score=40), _hit(103, score=30))
    responses[discovery._EFTS_URL].extend([page, page, page])

    before = discovery.discover_supply_chain(THEME, as_of=cutoff)
    _seed_watchlist()
    after = discovery.discover_supply_chain(THEME, as_of=cutoff)
    assert [r["symbol"] for r in before["candidates"]] == ["HELD-B", "WATCH", "OPT"]
    assert after["candidates"] == before["candidates"]
    for result in (before, after):
        assert result["status"] == "degraded"
        assert result["watchlist_status"] == "unavailable_as_of"
        assert result["watchlist_excluded"] is False
        assert discovery._error("watchlist", "watchlist_unavailable_as_of") in result["errors"]

    def no_current_ledger():
        pytest.fail("historical discovery tried to open the current ledger")

    monkeypatch.setattr(discovery, "PortfolioManager", no_current_ledger)
    assert discovery.discover_supply_chain(THEME, as_of=cutoff)["candidates"] == before["candidates"]


def test_timestamp_uses_completed_eastern_filing_days_and_normalizes_utc(sec):
    responses, calls = sec
    responses[discovery._EFTS_URL].append(_search_page(
        _hit(11, day="2025-10-05", score=30), _hit(11, day="2025-10-04", score=29), _hit(11),
    ))
    anchor = datetime(2025, 10, 5, 1, tzinfo=UTC)
    _seed_directory((11, "OPT", "Optics Corp"), at=anchor)
    _seed_directory((11, "NEW", "Future Listing"), at=anchor + timedelta(microseconds=1))
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-05T09:00:00+08:00")
    assert result["as_of"] == "2025-10-05T01:00:00+00:00"
    assert result["filing_cutoff_date"] == "2025-10-03"
    assert calls[0][1]["params"]["enddt"] == "2025-10-03"
    assert [row["filing_date"] for row in result["candidates"]] == ["2025-10-03"]
    assert [row["symbol"] for row in result["candidates"]] == ["OPT"]
    assert [url for url, *_ in calls] == [discovery._EFTS_URL]


@pytest.mark.parametrize(("as_of", "now", "instant", "filing_day"), [
    (None, "2025-10-10T01:00+00:00", "2025-10-10T01:00+00:00", "2025-10-09"),
    ("2025-10-10", "2025-10-10T01:00+00:00", "2025-10-10T01:00+00:00", "2025-10-09"),
    ("2025-10-09", "2025-10-10T01:00+00:00", "2025-10-10T01:00+00:00", "2025-10-09"),
    ("2025-03-09", "2025-03-11T01:00+00:00", "2025-03-10T03:59:59.999999+00:00", "2025-03-09"),
    ("2025-11-02", "2025-11-04T01:00+00:00", "2025-11-03T04:59:59.999999+00:00", "2025-11-02"),
    ("2025-10-05T03:59:59.999999Z", "2025-10-10T01:00+00:00", "2025-10-05T03:59:59.999999+00:00", "2025-10-03"),
    ("2025-10-05T04:00Z", "2025-10-10T01:00+00:00", "2025-10-05T04:00+00:00", "2025-10-04"),
    ("2025-10-11T00:00Z", "2025-10-10T01:00+00:00", "2025-10-10T01:00+00:00", "2025-10-08"),
    ("2000-12-31T12:00Z", "2025-10-10T01:00+00:00", "2000-12-31T12:00+00:00", "2000-12-31"),
])
def test_filing_day_and_instant_use_eastern_boundaries(as_of, now, instant, filing_day):
    cutoff = discovery._cutoff(as_of, datetime.fromisoformat(now))
    assert cutoff.filing_day == date.fromisoformat(filing_day)
    assert cutoff.instant == datetime.fromisoformat(instant)


@pytest.mark.parametrize("future_only", [False, True])
def test_historical_directory_missing_at_cutoff_fails_before_sec_requests(sec, future_only):
    _, calls = sec
    if future_only:
        # This is the first instant after the requested Eastern filing day.
        _seed_directory((11, "OPT", "Optics Corp"), at=datetime(2025, 10, 4, 4, tzinfo=UTC))

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-03")

    assert calls == []
    assert result["status"] == "error" and result["degraded"] is True
    assert result["candidates"] == [] and result["count"] == 0
    assert result["ticker_directory"] is None and result["pages_searched"] == 0
    assert result["errors"] == [{"source": "sec_tickers", "code": "directory_unavailable_as_of"}]


def test_pages_continue_until_distinct_issuers_and_stop_at_limit(sec):
    responses, calls = sec
    responses[discovery._EFTS_URL].extend([
        _search_page(_hit(11, score=3), _hit(11, score=4, serial=2), total=5),
        _search_page(_hit(12, score=6), _hit(13, score=5), _hit(11, score=9, serial=3), total=5),
    ])
    _seed_directory((11, "OPT", "Optics Corp"), (12, "NET", "Networks Corp"), (13, "SEMI", "Semi Corp"))
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, max_candidates=2, as_of="2025-10-05")
    assert result["pages_searched"] == 2
    assert [kw["params"]["from"] for url, kw, _ in calls if url == discovery._EFTS_URL] == [0, 2]
    assert [(row["symbol"], row["relevance_score"]) for row in result["candidates"]] == [("OPT", 9), ("NET", 6)]


@pytest.mark.parametrize("kwargs", [
    {"max_candidates": 0}, {"max_candidates": 26}, {"max_candidates": True}, {"theme": "  "},
    {"theme": "x" * 201}, {"as_of": "2025-10-03T12:00:00"}, {"as_of": "2025-02-30"},
])
def test_invalid_input_returns_structured_error_without_io(kwargs):
    result = discovery.discover_supply_chain(**{"theme": THEME, **kwargs})
    assert result["status"] == "error" and result["degraded"] is True
    assert result["errors"][0]["code"] == "invalid_argument"


@pytest.mark.parametrize(("agent", "code"), [
    (None, "missing_sec_user_agent"),
    ("", "missing_sec_user_agent"),
    ("DiscoveryTests/1.0 https://github.com/", "invalid_user_agent"),
    (f"filings@{CONTACT_DOMAIN}", "invalid_user_agent"),
    ("DiscoveryTests/1.0 (mailto:filings@users.noreply.github.com)", "invalid_user_agent"),
    (f"DiscoveryTests/1.0 No-Reply@{CONTACT_DOMAIN}", "invalid_user_agent"),
    ("DiscoveryTests/1.0 filings@sub.EXAMPLE.COM", "invalid_user_agent"),
    ("DiscoveryTests/1.0 filings@yourdomain.com", "invalid_user_agent"),
    ("DiscoveryTests/1.0 filings@edgar.test", "invalid_user_agent"),
    ("DiscoveryTests/1.0 filings@localhost", "invalid_user_agent"),
    ("DiscoveryTests/1.0 filings@not-a-valid-.net", "invalid_user_agent"),
    ("DiscoveryTests/1.0 filings@not..valid.net", "invalid_user_agent"),
    (f"DiscoveryTests/1.0 https://filings@{CONTACT_DOMAIN}/", "invalid_user_agent"),
    (f"{SEC_AGENT}\r\nX-Test: value", "invalid_user_agent"),
    (f"\t{SEC_AGENT}", "invalid_user_agent"),
    (f"é {SEC_AGENT}", "invalid_user_agent"),
])
def test_missing_or_invalid_sec_agent_fails_before_any_http(agent, code, sec, monkeypatch):
    _, calls = sec
    if agent is None:
        monkeypatch.delenv("OPENINVEST_SEC_USER_AGENT")
    else:
        monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", agent)

    result = discovery.discover_supply_chain(THEME, as_of="2025-10-03")

    assert calls == []
    assert result["status"] == "error" and result["degraded"] is True
    assert result["watchlist_status"] == "not_checked" and result["candidates"] == []
    assert result["errors"] == [{
        "source": "sec", "code": code,
        "hint": "Set OPENINVEST_SEC_USER_AGENT='AppName/1.0 contact@yourdomain.com' per SEC EDGAR Fair Access policy.",
    }]


def test_uninitialized_home_still_discovers_without_creating_memory(sec, tmp_path, monkeypatch):
    monkeypatch.setattr(yfinance.Ticker, "get_info", lambda self: {})
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    _seed_directory((11, "OPT", "Optics Corp"), at=NOW)
    result = discovery.discover_supply_chain(THEME)
    assert result["watchlist_status"] == "uninitialized"
    assert result["watchlist_excluded"] is False
    assert result["candidates"][0]["symbol"] == "OPT"
    assert not (tmp_path / "memory").exists()
    assert discovery._error("watchlist", "ledger_not_initialized") in result["errors"]


def test_unavailable_read_only_watchlist_is_explicit_and_corruption_propagates(sec, monkeypatch):
    def unavailable():
        raise ReadOnlyWalUnavailable("WAL unavailable")

    monkeypatch.setattr(discovery, "PortfolioManager", unavailable)
    responses, calls = sec
    responses[discovery._EFTS_URL].append(_search_page())
    result = discovery.discover_supply_chain(THEME)
    assert result["watchlist_status"] == "unavailable" and result["watchlist_excluded"] is False
    assert result["errors"] == [discovery._error("watchlist", "read_only_unavailable")]

    def corrupt():
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(discovery, "PortfolioManager", corrupt)
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        discovery.discover_supply_chain(THEME)
    assert len(calls) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_sec_retries_transient_status_and_sets_configured_agent(status, sec, monkeypatch):
    agent = f"Discovery Tests/2.0 (filings@{CONTACT_DOMAIN})"
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", agent)
    monkeypatch.setattr(yfinance.Ticker, "get_info", lambda self: {})
    responses, calls = sec
    responses[discovery._EFTS_URL].extend([(status, b"", {"Retry-After": "0"}), _search_page(_hit(11))])
    responses[discovery._TICKERS_URL].append(_directory((11, "OPT", "Optics Corp")))
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert result["count"] == 1
    assert [url for url, *_ in calls] == [discovery._EFTS_URL, discovery._EFTS_URL, discovery._TICKERS_URL]
    assert all(headers["User-Agent"] == agent for _, _, headers in calls)
    assert not any(error["source"] == "sec_efts" for error in result["errors"])


@pytest.mark.parametrize(("first", "expected", "attempts"), [
    ((403, b"", {}), {"code": "http_error", "http_status": 403}, 1),
    ((429, b"", {"Retry-After": "90"}), {"code": "rate_limited", "http_status": 429}, 1),
    ((503, b"", {}), {"code": "http_error", "http_status": 503}, 2),
    ((200, b"not JSON", {}), {"code": "invalid_json"}, 1),
    ({"hits": {"wrong_key": []}}, {"code": "invalid_response"}, 1),
    (requests.Timeout("simulated"), {"code": "transport_error"}, 1),
])
def test_sec_failures_are_structured(first, expected, attempts, sec):
    responses, calls = sec
    responses[discovery._EFTS_URL].extend([first] * attempts)
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert result["status"] == "error" and result["degraded"] is True
    assert result["candidates"] == []
    assert len(calls) == attempts
    error, = result["errors"]
    assert error["source"] == "sec_efts"
    assert {key: error[key] for key in expected} == expected


def test_failure_in_ticker_directory_remains_visible_and_stale_cache_is_usable(sec, monkeypatch):
    monkeypatch.setattr(yfinance.Ticker, "get_info", lambda self: {})
    responses, calls = sec
    responses[discovery._EFTS_URL].extend([_search_page(_hit(11))] * 2)
    responses[discovery._TICKERS_URL].extend([{"invalid": {}}, (403, {}, {})])
    failed = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert failed["status"] == "error" and failed["count"] == 0
    assert failed["errors"] == [discovery._error("sec_tickers", "invalid_response")]

    cache = market_cache.MarketCache()
    cache.put(discovery._DIRECTORY_SOURCE, "us", _directory((11, "OPT", "Optics Corp")),
              at=NOW - timedelta(days=2), ttl=timedelta(days=1))
    stale = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert len(calls) == 4
    assert stale["count"] == 1 and stale["status"] == "degraded"
    assert stale["ticker_directory"]["status"] == "stale"
    assert any(error.get("http_status") == 403 for error in stale["errors"])


def test_live_directory_refresh_preserves_earlier_observations(sec, monkeypatch):
    responses, calls = sec
    responses[discovery._EFTS_URL].extend([_search_page(_hit(11))] * 3)
    responses[discovery._TICKERS_URL].extend([
        _directory((11, "OLD", "Earlier Listing")),
        _directory((11, "NEW", "Later Listing")),
    ])
    monkeypatch.setattr(yfinance.Ticker, "get_info", lambda self: {})
    live = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert [row["symbol"] for row in live["candidates"]] == ["OLD"]

    monkeypatch.setattr(discovery, "utc_now", lambda: NOW + timedelta(days=2))
    live = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert [row["symbol"] for row in live["candidates"]] == ["NEW"]

    historical = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of=NOW.isoformat())
    assert [row["symbol"] for row in historical["candidates"]] == ["OLD"]
    assert historical["ticker_directory"]["observed_at"] == NOW.isoformat()
    assert [url for url, *_ in calls].count(discovery._TICKERS_URL) == 2


def test_all_malformed_efts_hits_return_an_error_across_pages(sec):
    missing_date = _hit(11)
    del missing_date["_source"]["file_date"]
    missing_accession = _hit(999)
    del missing_accession["_source"]["adsh"]
    del missing_accession["_id"]
    responses, calls = sec
    responses[discovery._EFTS_URL].extend([
        _search_page(None, {}, {"_source": []}, missing_date, total=7),
        _search_page(_hit(11, day="2025-02-30"), _hit(11, day="10/03/2025"), missing_accession, total=7),
    ])

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)

    assert result["status"] == "error" and result["degraded"] is True
    assert result["candidates"] == [] and result["pages_searched"] == 2
    assert result["errors"] == [{"source": "sec_efts", "code": "malformed_hits", "count": 7}]
    assert [url for url, *_ in calls] == [discovery._EFTS_URL, discovery._EFTS_URL]


@pytest.mark.parametrize("include_malformed", [False, True])
def test_legitimate_filtered_hits_are_distinct_from_malformed_hits(include_malformed, sec):
    _seed_watchlist()
    responses, _ = sec
    hits = [_hit(11), _hit(12), _hit(13, form="S-1"), _hit(13, day="2025-10-11"), _hit(999)]
    if include_malformed:
        hits.append({"_source": {"form": "10-K", "file_date": "2025-10-01", "adsh": "bad-accession"}})
    responses[discovery._EFTS_URL].append(_search_page(*hits))
    responses[discovery._TICKERS_URL].append(_directory(
        (11, "HELD-B", "Holding Corp"), (12, "WATCH", "Watch Corp"), (13, "OPT", "Optics Corp"),
    ))

    result = discovery.discover_supply_chain(THEME)

    assert result["watchlist_status"] == "applied" and result["watchlist_excluded"]
    assert result["status"] == ("degraded" if include_malformed else "ok")
    assert result["degraded"] is include_malformed and result["candidates"] == []
    expected = [{"source": "sec_efts", "code": "malformed_hits", "count": 1}] if include_malformed else []
    assert result["errors"] == expected


def test_empty_hits_page_with_outstanding_total_fails_search(sec):
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(total=5))

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)

    assert result["status"] == "error" and result["degraded"] is True
    assert result["candidates"] == []
    assert result["errors"] == [{"source": "sec_efts", "code": "empty_hits_page", "total": 5, "offset": 0}]


@pytest.mark.parametrize("total", [{"value": "5"}, -1, {"value": False}, None],
                         ids=["string_value", "negative", "boolean_value", "null"])
def test_empty_hits_page_with_invalid_total_fails_search(sec, total):
    responses, _ = sec
    responses[discovery._EFTS_URL].append({"hits": {"hits": [], "total": total}})

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)

    assert result["status"] == "error" and result["degraded"] is True
    assert result["candidates"] == []
    assert result["errors"] == [{"source": "sec_efts", "code": "invalid_response"}]


@pytest.mark.parametrize("total", [0, {"value": 0}], ids=["integer", "object"])
def test_empty_hits_page_with_zero_total_is_valid(sec, total):
    responses, _ = sec
    responses[discovery._EFTS_URL].append({"hits": {"hits": [], "total": total}})

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)

    assert result["status"] == "ok" and result["degraded"] is False
    assert result["candidates"] == [] and result["errors"] == []


@pytest.mark.parametrize(("second_page", "expected_error"), [
    ((403, b"", {}), discovery._error("sec_efts", "http_error", http_status=403, attempts=1)),
    (_search_page(total=2), discovery._error("sec_efts", "empty_hits_page", total=2, offset=1)),
], ids=["http_error", "empty_hits_page"])
def test_later_page_failure_returns_partial_candidates(sec, second_page, expected_error):
    responses, _ = sec
    responses[discovery._EFTS_URL].extend([_search_page(_hit(11), total=2), second_page])
    _seed_directory((11, "OPT", "Optics Corp"))
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-03")
    assert result["status"] == "degraded" and result["degraded"] is True
    assert [row["symbol"] for row in result["candidates"]] == ["OPT"]
    assert expected_error in result["errors"]


def test_unwritable_local_audit_cache_preserves_candidates(sec, monkeypatch):
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    _seed_directory((11, "OPT", "Optics Corp"))
    original_put = market_cache.MarketCache.put

    def read_only_audit(cache, source, *args, **kwargs):
        if source == discovery._AUDIT_SOURCE:
            raise PermissionError("simulated read-only cache")
        return original_put(cache, source, *args, **kwargs)

    monkeypatch.setattr(market_cache.MarketCache, "put", read_only_audit)
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-03")
    assert result["count"] == 1
    assert result["status"] == "degraded"
    assert result["audit_snapshot_status"] == "unavailable" and result["audit_snapshot_id"] is None
    assert discovery._error("audit_snapshot", "write_failed") in result["errors"]


@pytest.mark.skipif(os.name != "posix", reason="checks POSIX permissions")
@pytest.mark.parametrize("preexisting", [False, True])
def test_audit_database_and_sidecars_are_private(tmp_path, monkeypatch, preexisting):
    path = tmp_path / "db" / "supply-chain-discovery.sqlite3"
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
    original_put = market_cache.MarketCache.put
    if preexisting:
        market_cache.MarketCache(path=path).put(discovery._AUDIT_SOURCE, "old", {}, at=NOW)
        path.chmod(0o644)

    def put_with_sidecars(cache, source, *args, **kwargs):
        assert S_IMODE(path.stat().st_mode) == 0o600
        if not preexisting:
            assert S_IMODE(path.parent.stat().st_mode) == 0o700
        original_put(cache, source, *args, **kwargs)
        # Simulate sidecars still present at connection close with older modes.
        for sidecar in sidecars:
            sidecar.touch()
            sidecar.chmod(0o666)

    monkeypatch.setattr(market_cache.MarketCache, "put", put_with_sidecars)
    discovery._save_snapshot("snapshot", {"theme": THEME}, NOW, monotonic() + 2)
    assert all(S_IMODE(file.stat().st_mode) == 0o600 for file in [path, *sidecars])


@pytest.mark.parametrize("database", ["supply-chain-discovery", "form4-radar"])
def test_gitignore_covers_account_audit_db_and_exact_sidecars(tmp_path, database):
    gitignore = Path(__file__).resolve().parents[1] / ".gitignore"
    (tmp_path / ".gitignore").write_bytes(gitignore.read_bytes())
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    paths = [f"db/{database}.sqlite3{suffix}" for suffix in ("", "-wal", "-shm", "-journal")]
    # 使用 NUL 分隔文件名，避免 Windows 的 CRLF 被 Git 当成路径的一部分。
    result = subprocess.run(
        ["git", "-C", str(tmp_path), "check-ignore", "--no-index", "--stdin", "-z"],
        input="\0".join([*paths, f"db/{database}.sqlite3-backup", "other/audit.sqlite3", ""]),
        text=True, capture_output=True, check=True,
    )
    assert result.stdout.split("\0") == [*paths, ""]


def test_deadline_bounds_even_a_stalled_http_transport(monkeypatch):
    entered, release, exited = Event(), Event(), Event()

    def stalled(*args, **kwargs):
        entered.set()
        try:
            release.wait(timeout=4)
        finally:
            exited.set()
        raise requests.Timeout("simulated")

    monkeypatch.setattr(requests.Session, "get", stalled)
    monkeypatch.setattr(discovery, "_SEC_BUDGET", 0.12)
    monkeypatch.setattr(discovery, "_WALL_BUDGET", 0.16)
    started = monotonic()
    try:
        result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
        assert entered.is_set()
        assert monotonic() - started < 1
        assert result["status"] == "error" and result["errors"][0]["code"] == "deadline_exceeded"
    finally:
        release.set()
        assert exited.wait(timeout=2)


def test_low_remaining_budget_skips_optional_context_and_keeps_sec_candidates(sec, monkeypatch):
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11, score=3), _hit(12, score=7)))
    _seed_directory((11, "OPT", "Optics Corp"), (12, "FIBR", "Fiber Corp"))
    clock = 100.0
    original_result = discovery._result

    def finish_search(future, deadline, source):
        nonlocal clock
        value = original_result(future, deadline, source)
        if source == "sec":
            clock += discovery._WALL_BUDGET - 0.5
        return value

    def unexpected_context(*args):
        pytest.fail("optional context should be skipped with only half a second left")

    monkeypatch.setattr(discovery, "monotonic", lambda: clock)
    monkeypatch.setattr(discovery, "_result", finish_search)
    monkeypatch.setattr(discovery, "_attach_context", unexpected_context)

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-03")

    assert result["status"] == "degraded" and result["degraded"] is True
    assert [row["symbol"] for row in result["candidates"]] == ["FIBR", "OPT"]
    for candidate in result["candidates"]:
        assert candidate["liquidity_screen"] == "unknown"
        assert candidate["market_cap_band"] == "unknown"
    assert discovery._error("market", "deadline_exceeded") in result["errors"]
    assert discovery._error("news", "deadline_exceeded") in result["errors"]


def test_timeout_during_optional_market_lookup_keeps_sec_evidence(sec, monkeypatch):
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11, day=NOW.date().isoformat())))
    responses[discovery._TICKERS_URL].append(_directory((11, "OPT", "Optics Corp")))
    entered, release, exited = Event(), Event(), Event()

    def stalled(*args):
        entered.set()
        try:
            release.wait(timeout=4)
            return {}, []
        finally:
            exited.set()

    # 只计可选行情阶段，排除前面的 SEC 目录缓存和后面的审计落盘时间。
    attach = discovery._attach_context
    durations = []

    def timed_context(*args, **kwargs):
        started = monotonic()
        result = attach(*args, **kwargs)
        durations.append(monotonic() - started)
        assert not exited.is_set()
        return result

    monkeypatch.setattr(discovery, "_attach_context", timed_context)
    monkeypatch.setattr(discovery, "_market_quote", stalled)
    monkeypatch.setattr(discovery, "_CONTEXT_BUDGET", 0.12)
    try:
        result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
        assert entered.is_set()
        assert len(durations) == 1 and durations[0] < 2
        assert result["status"] == "degraded" and result["count"] == 1
        assert result["candidates"][0]["liquidity_screen"] == "unknown"
        assert result["audit_snapshot_status"] == "stored"
        assert discovery._error("market", "deadline_exceeded", symbol="OPT") in result["errors"]
    finally:
        release.set()
        assert exited.wait(timeout=2)


def test_market_screen_ranks_liquid_small_mid_and_marks_missing_metrics(sec, monkeypatch, tmp_path):
    responses, _ = sec
    symbols = ["THIN", "UNKN", "LARG", "SMAL", "MIDS"]
    page = _search_page(*(_hit(i, score=100 - i) for i in range(1, 6)))
    responses[discovery._EFTS_URL].extend([page, page])
    responses[discovery._TICKERS_URL].append(_directory(
        *((i, symbol, f"Issuer {i}") for i, symbol in enumerate(symbols, 1)),
    ))
    quote_rows = {
        "THIN": {"currency": "USD", "marketCap": 150e6, "regularMarketPrice": 10, "averageVolume": 1000},
        "UNKN": {"currency": "JPY", "marketCap": 500e6, "regularMarketPrice": 10, "averageVolume": 500000},
        "LARG": {"currency": "USD", "marketCap": 20e9, "regularMarketPrice": 50, "averageDailyVolume3Month": 500000},
        "SMAL": {"currency": "USD", "marketCap": 500e6, "regularMarketPrice": 10, "averageDailyVolume3Month": 100000},
        "MIDS": {"currency": "USD", "marketCap": 5e9, "regularMarketPrice": 30, "averageVolume": 100000},
    }
    monkeypatch.setattr(yfinance.Ticker, "get_info", lambda self: quote_rows[self.ticker])
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    rows = result["candidates"]
    assert [row["symbol"] for row in rows] == ["SMAL", "MIDS", "LARG", "UNKN", "THIN"]
    assert [row["market_cap_band"] for row in rows] == ["small", "mid", "large", "unknown", "micro"]
    assert [row["liquidity_screen"] for row in rows] == ["liquid", "liquid", "liquid", "unknown", "thin"]
    assert rows[0]["avg_dollar_volume"] == 1_000_000
    assert rows[3]["market_cap"] is None and rows[3]["avg_dollar_volume"] is None
    assert result["status"] == "degraded" and discovery._error("market", "screen_incomplete") in result["errors"]
    audit = market_cache.MarketCache(path=tmp_path / "db" / "supply-chain-discovery.sqlite3")
    assert audit.get(discovery._AUDIT_SOURCE, result["audit_snapshot_id"], at=NOW)["candidates"][0]["price"] == 10
    if os.name == "posix":
        assert S_IMODE(audit.path.parent.stat().st_mode) == 0o700
        assert S_IMODE(audit.path.stat().st_mode) == 0o600

    _seed_directory(*((i, symbol, f"Issuer {i}") for i, symbol in enumerate(symbols, 1)), at=NOW - timedelta(days=1))
    historical = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-09")
    assert historical["count"] == len(symbols)
    assert all(row["market_cap"] is None and row["price"] is None for row in historical["candidates"])


def test_other_symbols_written_later_preserve_historical_market_quotes(sec, monkeypatch):
    responses, _ = sec
    aaa_page = _search_page(_hit(11))
    responses[discovery._EFTS_URL].extend([aaa_page, aaa_page, _search_page(_hit(22)), aaa_page])
    directory = _directory((11, "AAA", "Issuer A"), (22, "ZZZ", "Issuer Z"))
    responses[discovery._TICKERS_URL].extend([directory, directory])
    lookups = []

    def get_info(ticker):
        lookups.append(ticker.ticker)
        return {"currency": "USD", "regularMarketPrice": {"AAA": 10, "ZZZ": 20}[ticker.ticker],
                "marketCap": 500e6, "averageVolume": 200_000}

    monkeypatch.setattr(yfinance.Ticker, "get_info", get_info)
    live = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert live["candidates"][0]["price"] == 10
    cutoff = live["as_of"]

    before = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of=cutoff)
    earlier, = before["candidates"]
    assert earlier["symbol"] == "AAA" and earlier["price"] == 10
    assert earlier["market_observed_at"] == cutoff

    later_now = NOW + timedelta(days=2)
    monkeypatch.setattr(discovery, "utc_now", lambda: later_now)
    later = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    unrelated, = later["candidates"]
    assert unrelated["symbol"] == "ZZZ" and unrelated["price"] == 20
    assert unrelated["market_observed_at"] == later_now.isoformat()

    after = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of=cutoff)
    historical, = after["candidates"]
    for key in ("symbol", "price", "market_observed_at", "avg_dollar_volume", "market_cap"):
        assert historical[key] == earlier[key]
    assert lookups == ["AAA", "ZZZ"]


@pytest.mark.parametrize(("age", "live_price"), [
    (timedelta(hours=24), 10),
    (timedelta(hours=24, microseconds=1), 20),
], ids=["24_hours", "older_than_24_hours"])
def test_live_market_quote_refreshes_only_after_24_hours(monkeypatch, age, live_price):
    observed = NOW - age
    cached = {"price": 10, "market_observed_at": observed.isoformat()}
    market_cache.MarketCache().put(discovery._QUOTE_SOURCE, "AAA", cached,
                                   scope=observed.isoformat(timespec="microseconds"), at=observed,
                                   ttl=timedelta(hours=24))
    monkeypatch.setattr(yfinance.Ticker, "get_info",
                        lambda self: {"currency": "USD", "regularMarketPrice": 20})

    historical, historical_errors = discovery._market_quote("AAA", NOW, False, monotonic() + 2)
    live, live_errors = discovery._market_quote("AAA", NOW, True, monotonic() + 2)

    assert historical == cached and historical_errors == []
    assert live["price"] == live_price and live_errors == []


@pytest.mark.parametrize(("quote_available", "second_issue"), [
    (False, {"source": "market", "code": "quote_unavailable", "symbol": "OPT"}),
    (True, {"source": "market_cache", "code": "write_failed", "symbol": "OPT"}),
], ids=["quote_unavailable", "cache_write_failed"])
def test_market_quote_preserves_cache_read_error(sec, monkeypatch, quote_available, second_issue):
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    responses[discovery._TICKERS_URL].append(_directory((11, "OPT", "Optics Corp")))
    original_latest = market_cache.MarketCache.latest
    original_put = market_cache.MarketCache.put

    def latest(cache, source, *args, **kwargs):
        if source == discovery._QUOTE_SOURCE:
            raise sqlite3.DatabaseError("quote cache read failed")
        return original_latest(cache, source, *args, **kwargs)

    def put(cache, source, *args, **kwargs):
        if source == discovery._QUOTE_SOURCE:
            raise sqlite3.DatabaseError("quote cache write failed")
        return original_put(cache, source, *args, **kwargs)

    def get_info(ticker):
        if not quote_available:
            raise OSError("market data unavailable")
        return {"currency": "USD", "regularMarketPrice": 10}

    monkeypatch.setattr(market_cache.MarketCache, "latest", latest)
    monkeypatch.setattr(market_cache.MarketCache, "put", put)
    monkeypatch.setattr(yfinance.Ticker, "get_info", get_info)

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)

    assert result["status"] == "degraded" and result["count"] == 1
    assert result["candidates"][0]["symbol"] == "OPT"
    assert {"source": "market_cache", "code": "read_failed", "symbol": "OPT"} in result["errors"]
    assert second_issue in result["errors"]


def test_market_rate_limit_is_distinct_from_missing_quote(sec, monkeypatch):
    from yfinance.exceptions import YFRateLimitError

    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    responses[discovery._TICKERS_URL].append(_directory((11, "OPT", "Optics Corp")))

    def limited(_ticker):
        raise YFRateLimitError()

    monkeypatch.setattr(yfinance.Ticker, "get_info", limited)
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert result["status"] == "degraded" and result["count"] == 1
    assert result["candidates"][0]["liquidity_screen"] == "unknown"
    assert discovery._error("market", "rate_limited", symbol="OPT") in result["errors"]
    assert not any(err["code"] == "quote_unavailable" for err in result["errors"])


def test_malformed_market_provider_response_does_not_lose_candidate(sec, monkeypatch):
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    responses[discovery._TICKERS_URL].append(_directory((11, "OPT", "Optics Corp")))

    def malformed(*args):
        raise AttributeError("malformed nested provider response")

    monkeypatch.setattr(yfinance.Ticker, "get_info", malformed)
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False)
    assert result["status"] == "degraded" and result["count"] == 1
    assert result["candidates"][0]["liquidity_screen"] == "unknown"
    assert discovery._error("market", "quote_unavailable", symbol="OPT") in result["errors"]


def test_news_context_checks_acquisition_and_latest_crawl_at_cutoff(sec, tmp_path):
    from openinvest.core.config import set_config_override

    path = tmp_path / "news.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE rss_items (
            title TEXT, feed_id TEXT, url TEXT, published_at TEXT, summary TEXT,
            first_crawl_time TEXT, last_crawl_time TEXT)""")
        db.executemany("INSERT INTO rss_items VALUES (?, 'rss', ?, '2025-10-02T08:00:00Z', '', ?, ?)", [
            (f"{THEME} capacity pressure", "https://example.com/visible",
             "2025-10-02T09:00:00Z", "2025-10-03T10:00:00Z"),
            (f"{THEME} revised headline", "https://example.com/revised",
             "2025-10-02T09:00:00Z", "2025-10-06T10:00:00Z"),
            (f"{THEME} late acquisition", "https://example.com/late",
             "2025-10-06T09:00:00Z", "2025-10-06T10:00:00Z"),
        ])
    set_config_override({"intel": {"trendradar_path": str(path)}})
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    _seed_directory((11, "OPT", "Optics Corp"))
    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-04")
    assert result["candidates"][0]["symbol"] == "OPT"
    assert result["news_context"]["status"] == "ok"
    visible, = result["news_context"]["items"]
    assert visible["url"] == "https://example.com/visible"
    assert visible["visible_at"] == "2025-10-03T10:00:00+00:00"


@pytest.mark.parametrize(("path_name", "schema", "error_code"), [
    ("missing", None, "database_unavailable"),
    (".", None, "database_unavailable"),
    ("news.db", "CREATE TABLE metadata (name TEXT);", "invalid_data"),
    ("news.db", "CREATE TABLE rss_items (feed_id TEXT); INSERT INTO rss_items VALUES ('rss');", "invalid_data"),
    ("news.db", "CREATE TABLE rss_items (feed_id TEXT);", "invalid_data"),
    ("news.db", "CREATE TABLE rss_items (feed_id TEXT, title TEXT);", None),
], ids=["missing_path", "empty_directory", "missing_tables", "missing_title", "empty_missing_title", "empty_items"])
def test_trendradar_context_preserves_sec_candidates(sec, tmp_path, path_name, schema, error_code):
    from openinvest.core.config import set_config_override

    path = tmp_path / path_name
    if schema is not None:
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(schema)
    set_config_override({"intel": {"trendradar_path": str(path)}})
    responses, _ = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    _seed_directory((11, "OPT", "Optics Corp"))

    result = discovery.discover_supply_chain(THEME, exclude_watchlist=False, as_of="2025-10-04")

    assert [row["symbol"] for row in result["candidates"]] == ["OPT"]
    news_errors = [err for err in result["errors"] if err["source"] == "news"]
    if error_code is not None:
        assert result["status"] == "degraded" and result["degraded"] is True
        assert result["news_context"] == {"status": "unavailable", "items": []}
        assert news_errors == [{"source": "news", "code": error_code}]
    else:
        assert result["news_context"] == {"status": "ok", "items": []}
        assert news_errors == []


def test_mcp_schema_tool_call_and_closed_advisory_gate(sec, monkeypatch):
    from mcp.server.fastmcp.exceptions import ToolError
    from mcp.shared.memory import create_connected_server_and_client_session
    from openinvest.connectors import mcp_server

    responses, calls = sec
    responses[discovery._EFTS_URL].append(_search_page())
    _seed_directory((11, "OPT", "Optics Corp"))

    async def run():
        async with create_connected_server_and_client_session(mcp_server.mcp) as client:
            tools = await client.list_tools()
            tool = next(item for item in tools.tools if item.name == "discover_supply_chain")
            assert tool.annotations is not None
            assert tool.annotations.readOnlyHint is False
            assert tool.annotations.destructiveHint is False
            assert tool.annotations.idempotentHint is False
            schema = tool.inputSchema
            assert schema["required"] == ["theme"]
            assert schema["properties"]["exclude_watchlist"]["default"] is True
            assert "Eastern filing date" in schema["properties"]["as_of"]["description"]
            limit = schema["properties"]["max_candidates"]
            assert (limit["minimum"], limit["maximum"], limit["default"]) == (1, 25, 10)
            result = await client.call_tool(tool.name, {"theme": THEME, "exclude_watchlist": False,
                                                        "max_candidates": 3, "as_of": "2025-10-03"})
            assert not result.isError and result.structuredContent["result"]["status"] == "ok"
            assert result.structuredContent["result"]["as_of"] == "2025-10-03"

    asyncio.run(run())
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
    with pytest.raises(RuntimeError, match="disabled in advisory mode"):
        mcp_server.discover_supply_chain(THEME, exclude_watchlist=False)
    with pytest.raises(ToolError, match="disabled in advisory mode"):
        asyncio.run(mcp_server.mcp.call_tool("discover_supply_chain", {"theme": THEME, "exclude_watchlist": False}))
    assert len(calls) == 1


def test_cli_calls_discovery_and_writes_json(sec, monkeypatch, capfd):
    from openinvest import cli

    responses, calls = sec
    responses[discovery._EFTS_URL].append(_search_page(_hit(11)))
    _seed_directory((11, "OPT", "Optics Corp"))
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "discover-supply-chain", THEME, "--no-exclude-watchlist",
                                     "--max-candidates", "1", "--as-of", "2025-10-03", "--json"])
    cli.main()
    result = json.loads(capfd.readouterr().out)
    assert result["watchlist_status"] == "disabled"
    assert result["candidates"][0]["symbol"] == "OPT"
    assert result["audit_snapshot_id"]
    assert calls[0][1]["params"]["q"] == THEME


def test_cli_help_shows_required_sec_agent_and_eastern_cutoff(monkeypatch, capfd):
    from openinvest import cli

    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "discover-supply-chain", "--help"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    help_text = capfd.readouterr().err
    assert "OPENINVEST_SEC_USER_AGENT" in help_text
    assert "实际可联系的邮箱" in help_text
    assert "美东公告日" in help_text
