"""公开索引结构的离线回归。所有原文、时间与报价均为合成样本。"""
from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import date
from threading import Barrier, Event

import pytest
import requests

from openinvest.services import discovery_radar as radar
from openinvest.services import form4_market as market
from openinvest.services import form4_scan as scan
from openinvest.services import supply_chain_discovery as sec
from tests.test_discovery_radar import filing, submission, with_large_image

DAY = "2025-12-23"
AT = "2025-12-23T21:10:00Z"
BEFORE = "2025-12-23T21:09:59Z"
HEADER = "CIK|Company Name|Form Type|Date Filed|File Name\n" + "-" * 76 + "\n"


def accession(i):
    return filing(i)["accession"]


def entry(seq, cik=88, kind="4", stamp="20251223"):
    return f"{cik}|Company|{kind}|{stamp}|edgar/data/{cik}/{accession(seq)}.txt\n"


def body(i, code="P"):
    return submission(i, i, accepted="20251223160000", day="20251223", date="2025-12-22", code=code)


def jsonl(path, *values):
    path.write_text("".join(json.dumps(v) + "\n" for v in values), encoding="utf-8")
    return path


def cap(value=300_000_000, **kw):
    return {"issuer_cik": "88", "symbol": "DEMO", "currency": "USD", "market_cap_usd": value,
            "source": "offline_test", "observed_at": BEFORE, **kw}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(radar, "INVEST_ROOT", tmp_path / "state")
    for key in ("INVEST_ADVISORY_MODE", "INVEST_API_BASE", "OPENINVEST_SEC_USER_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: pytest.fail("意外联网"))


@pytest.fixture
def archive(tmp_path):
    index = tmp_path / "master.idx"
    index.write_text(HEADER + entry(1) + entry(1, 1) + entry(2) + entry(3) + entry(4, kind="4/A")
                     + entry(5, kind="3") + entry(6) + entry(6, 1) + entry(6, 2), encoding="utf8")
    for i in (1, 2, 3):
        (tmp_path / (accession(i) + ".txt")).write_text(body(i, "M" if i == 3 else "P"), encoding="utf8")
    times = jsonl(tmp_path / "times.jsonl", *[
        {"accession": accession(i), "filed_at": BEFORE if i == 1 else AT} for i in (1, 2, 3)
    ])
    return {"index": index, "filings_dir": tmp_path, "filed_times": times, "as_of": AT}


def test_index_dedup_dated_header_and_delayed_forms():
    preamble = "Last Data Received:   Dec 23, 2025\n"
    data = (preamble + HEADER + entry(1) + entry(1, 1) + entry(2, stamp="20251222")
            + entry(3, kind="8-K", stamp="20251212")).encode()
    entries, stats = scan.parse_master(data, date.fromisoformat(DAY))
    assert entries[accession(1)].ids == {"0000000001", "0000000088"}
    assert stats["duplicate_rows"] == 1 and stats["earlier_filing_dates"] == 1
    with pytest.raises(ValueError):
        scan.parse_master(data, date(2025, 12, 24))


@pytest.mark.parametrize("invalid", [
    "rate limited", HEADER, HEADER + "truncated", HEADER + entry(1).replace("edgar/data", "https://host"),
    HEADER + entry(1).replace("edgar/data/88", "edgar/data/7"),
    HEADER + entry(1, stamp="20251224"), HEADER + entry(1) + entry(1, kind="4/A"),
])
def test_invalid_index_not_empty_results(invalid):
    with pytest.raises(ValueError):
        scan.parse_master(invalid.encode(), date.fromisoformat(DAY))


def test_resume_and_boundaries(archive, tmp_path):
    caps = jsonl(tmp_path / "caps.jsonl", cap())
    run = scan.scan_form4(DAY, **archive, limit=1, caps=caps)
    assert run["status"] == "partial"
    assert run["collection"]["remaining"] == 2
    assert run["collection"]["original_filings"] == 4
    assert run["collection"]["joint_excluded"] == run["collection"]["amendments_excluded"] == 1
    run = scan.scan_form4(DAY, **archive, caps=caps)
    assert run["status"] == "ok" and run["cap_import"]["inserted"] == 0
    counts = run["collection"]
    assert counts["already_processed"] == counts["no_purchase"] == counts["inserted"] == 1
    row, = run["radar"]["candidates"]
    assert row["market_cap_band"] == "small" and row["market_cap_usd"] == 300_000_000
    assert row["score"] == 2
    assert not radar.get_discovery_radar(as_of=BEFORE)["candidates"]
    for path in tmp_path.glob("*.txt"):
        path.unlink()
    final = scan.scan_form4(DAY, **archive)
    assert final["collection"]["already_processed"] == 3 and final["collection"]["remaining"] == 0
    assert run["radar"] == final["radar"]


def test_conflicting_symbols_keep_receipts_but_skip_cap_match(archive, tmp_path):
    other = tmp_path / (accession(1) + ".txt")
    other.write_text(body(1).replace("DEMO", "OTHER"), encoding="utf8")
    quotes = jsonl(tmp_path / "caps.jsonl", cap(), cap(symbol="OTHER"))
    for _ in range(2):
        result = scan.scan_form4(DAY, caps=quotes, **archive)
        assert result["status"] == "partial"
        assert result["collection"]["remaining"] == 0
        assert result["radar"]["market_cap_filter"]["ambiguous_symbol"] == 1
        assert result["radar"]["candidates"] == []
    assert result["collection"]["already_processed"] == 3


def test_partial_failures_are_retryable(archive, tmp_path):
    file = tmp_path / (accession(1) + ".txt")
    file.unlink()
    other = tmp_path / (accession(2) + ".txt")
    other.write_text(body(12), encoding="utf8")
    first = scan.scan_form4(DAY, **archive)
    assert first["status"] == "partial"
    assert first["collection"]["failed"] == 2 and first["collection"]["no_purchase"] == 1
    file.write_text(body(1), encoding="utf8")
    other.write_text(body(2), encoding="utf8")
    retry = scan.scan_form4(DAY, **archive)
    assert retry["collection"]["remaining"] == 0 and retry["collection"]["inserted"] == 2
    assert retry["status"] == "partial" and retry["radar"]["market_cap_filter"]["missing"] == 1


def test_observation_time_never_backdated(archive):
    params = dict(archive)
    params.pop("filed_times")
    result = scan.scan_form4(DAY, **params)
    assert result["collection"]["observed_only"] == 3
    assert not result["radar"]["candidates"]
    assert not radar.get_discovery_radar(as_of=AT)["candidates"]
    with sqlite3.connect(radar._database()) as db:
        receipt = db.execute("SELECT visible_at,basis FROM form4_scans LIMIT 1").fetchone()
        assert receipt[1] == "observed" and radar._instant(receipt[0]) > radar._instant(AT)
    with pytest.raises(ValueError, match="冲突"):
        scan.scan_form4(DAY, **archive)


@pytest.mark.parametrize("amount,category", [
    (299_999_999, None), (300_000_000, "small"), (1_999_999_999, "small"),
    (2_000_000_000, "mid"), (9_999_999_999, "mid"), (10_000_000_000, None),
])
def test_market_bands(archive, tmp_path, amount, category):
    run = scan.scan_form4(DAY, **archive, caps=jsonl(tmp_path / "prices", cap(amount)))
    result = run["radar"]
    assert result["market_cap_filter"]["out_of_range"] == int(category is None)
    assert [r["market_cap_band"] for r in result["candidates"]] == ([category] if category else [])
    assert len(radar.get_discovery_radar(as_of=AT)["candidates"]) == 1


def test_no_future_stale_symbol_or_issuer_fallback(archive, tmp_path):
    quotes = jsonl(tmp_path / "caps", cap(issuer_cik="89"), cap(symbol="OTHER"),
                   cap(observed_at="2025-12-23T21:10:01Z"))
    run = scan.scan_form4(DAY, **archive, caps=quotes)
    assert run["radar"]["market_cap_filter"]["missing"] == 1
    market.import_caps(jsonl(tmp_path / "caps", cap(observed_at="2025-12-22T21:09:59Z")))
    assert radar.get_discovery_radar(as_of=AT, min_cap_usd=1)["market_cap_filter"]["stale"] == 1
    market.import_caps(jsonl(tmp_path / "caps", cap(123, observed_at="2025-12-22T21:10:00Z")))
    assert radar.get_discovery_radar(as_of=AT, min_cap_usd=1)["candidates"][0]["market_cap_usd"] == 123
    assert not radar.get_discovery_radar(as_of=AT, min_cap_usd=124)["candidates"]
    assert radar.get_discovery_radar(as_of="2025-12-23T21:10:01Z", max_cap_usd=400_000_000)["candidates"]


@pytest.mark.parametrize("bad", [
    cap(0), cap(-1), cap(True), cap(1.2), cap(currency="CNY"), cap(source="bad\nsource"),
    cap(issuer_cik=""), cap(observed_at="2025-12-23"),
])
def test_invalid_quotes_rollback(tmp_path, archive, bad):
    scan.scan_form4(DAY, **archive)
    with pytest.raises(ValueError):
        market.import_caps(jsonl(tmp_path / "caps", cap(), bad))
    assert radar.get_discovery_radar(min_cap_usd=1, as_of=AT)["market_cap_filter"]["missing"] == 1


def test_snapshot_conflict_and_time_integrity(tmp_path, archive):
    scan.scan_form4(DAY, **archive, caps=jsonl(tmp_path / "caps", cap()))
    with pytest.raises(ValueError, match="冲突"):
        market.import_caps(jsonl(tmp_path / "caps", cap(4, observed_at=AT), cap(2)))
    assert radar.get_discovery_radar(as_of=AT, max_cap_usd=10**10)["candidates"][0]["market_cap_usd"] == 300_000_000
    with pytest.raises(ValueError):
        scan.scan_form4(DAY, **archive, refresh_caps=True)
    with pytest.raises(ValueError):
        scan.scan_form4(DAY, **archive, min_cap_usd=321, max_cap_usd=123)


def test_live_cap_cache_isolated_by_issuer(monkeypatch, tmp_path):
    import yfinance

    cache = sec.MarketCache(path=tmp_path / "q.db")
    monkeypatch.setattr(sec, "MarketCache", lambda: cache)
    # 先前只按股票代码缓存的供应链报价没有发行人凭据，不能转交给雷达。
    stamp = sec.utc_now()
    previous = {"market_cap": 40_000_000, "market_observed_at": stamp.isoformat()}
    cache.put(sec._QUOTE_SOURCE, "DEMO", previous, scope=stamp.isoformat(), at=stamp)
    directory = {88: sec._Issuer("First", ["DEMO"])}
    monkeypatch.setattr(market, "_live_directory", lambda: directory)
    calls = []

    def quote(stock):
        calls.append(stock.ticker)
        return {"symbol": stock.ticker, "currency": "USD", "marketCap": len(calls) * 400_000_000}

    monkeypatch.setattr(yfinance.Ticker, "get_info", quote)
    first = [{"issuer_cik": "88", "symbol": "DEMO"}]
    assert market.refresh_caps(first)["inserted"] == 1
    assert market.refresh_caps([{"issuer_cik": "0000000088", "symbol": "DEMO"}])["inserted"] == 0
    # 目录将同一代码转给另一家公司，即使旧报价未满一天，也必须新查。
    directory.clear()
    directory[77] = sec._Issuer("Second", ["DEMO"])
    second = [{"issuer_cik": "77", "symbol": "DEMO"}]
    assert market.refresh_caps(second)["inserted"] == 1
    assert market.refresh_caps(second)["inserted"] == 0
    assert calls == ["DEMO", "DEMO"]
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT issuer,amount FROM form4_caps ORDER BY issuer").fetchall() == [
            ("0000000077", 800_000_000), ("0000000088", 400_000_000)
        ]
    assert cache.latest(sec._QUOTE_SOURCE, "DEMO", "", at=sec.utc_now()).value == previous


@pytest.mark.parametrize("symbol", ["DEMO", "DEMO.B"])
def test_live_cap_rejects_ambiguous_directory_without_quote(monkeypatch, symbol):
    ticker = symbol.replace(".", "-")
    owners = {i: sec._Issuer(str(i), [ticker]) for i in (77, 88)}
    monkeypatch.setattr(market, "_live_directory", lambda: owners)
    monkeypatch.setattr(sec, "_submit", lambda *a: pytest.fail("归属不唯一时不应发起报价"))
    report = market.refresh_caps([{"issuer_cik": "88", "symbol": symbol}])
    assert report == {"requested": 1, "unverified": 1, "unavailable": 0, "received": 0, "inserted": 0}
    assert not radar._database().exists()


@pytest.mark.parametrize("returned", [None, "", "WRONG", True])
def test_live_cap_requires_provider_symbol(monkeypatch, tmp_path, returned):
    import yfinance

    cache = sec.MarketCache(path=tmp_path / "q.db")
    monkeypatch.setattr(sec, "MarketCache", lambda: cache)
    # 即便股票代码恰好能用布尔值转换成同名字符串，也必须由行情源明确返回字符串。
    monkeypatch.setattr(market, "_live_directory", lambda: {88: sec._Issuer("Demo", ["TRUE"])})
    info = {"currency": "USD", "marketCap": 400_000_000}
    if returned is not None:
        info["symbol"] = returned
    monkeypatch.setattr(yfinance.Ticker, "get_info", lambda _: info)
    report = market.refresh_caps([{"issuer_cik": "88", "symbol": "TRUE"}])
    assert report["unavailable"] == 1 and report["inserted"] == report["received"] == 0
    assert not radar._database().exists()


def test_live_cap_quotes_require_matching_current_cik(monkeypatch, tmp_path):
    monkeypatch.setattr(market, "_live_directory", lambda: {88: sec._Issuer("Demo", ["DEMO"])})
    calls = []
    def quote(ticker, now, live, deadline, issuer_cik):
        assert issuer_cik == "0000000088"
        calls.append(ticker)
        return {"market_cap": 456_000_000, "market_observed_at": now.isoformat()}, []
    monkeypatch.setattr(sec, "_market_quote", quote)
    report = market.refresh_caps([{"issuer_cik":"88", "symbol":"DEMO"}, {"issuer_cik":"77", "symbol":"DEMO"}])
    assert calls == ["DEMO"] and report["unverified"] == 1 and report["inserted"] == 1
    assert radar.get_discovery_radar()["status"] == "no_data"


@pytest.mark.parametrize(("failure", "stop"), [
    ("provider", "rate_limited"), (429, "rate_limited"), (403, "access_denied"),
    (503, None), ("unavailable", None),
])
def test_live_cap_rate_limit_keeps_prior_caps_and_stops_new_requests(monkeypatch, tmp_path, failure, stop):
    import yfinance
    from yfinance.exceptions import YFRateLimitError

    cache = sec.MarketCache(path=tmp_path / "q.db")
    monkeypatch.setattr(sec, "MarketCache", lambda: cache)
    listing = {i: sec._Issuer(s, [s]) for i, s in ((81, "ALFA"), (82, "BETA"), (83, "GAMMA"))}
    monkeypatch.setattr(market, "_live_directory", lambda: listing)
    candidates = [{"issuer_cik": str(i), "symbol": s} for i, s in (
        (81, "ALFA"), (82, "BETA"), (84, "DEMO"), (83, "GAMMA"), (85, None),
    )]
    calls = []

    def quote(ticker):
        symbol = ticker.ticker
        calls.append(symbol)
        if symbol == "BETA" and failure is not None:
            if failure == "provider":
                raise YFRateLimitError()
            if failure == "unavailable":
                raise OSError("临时断开")
            response = requests.Response()
            response.status_code = failure
            raise requests.HTTPError("不应出现在回执中的原始响应", response=response)
        return {"currency": "USD", "marketCap": 456_000_000, "symbol": symbol}

    monkeypatch.setattr(yfinance.Ticker, "get_info", quote)
    report = market.refresh_caps(candidates)
    assert calls == (["ALFA", "BETA"] if stop else ["ALFA", "BETA", "GAMMA"])
    assert report.get("stopped_on") == stop
    assert report.get("skipped_after_stop", 0) == int(bool(stop))
    assert report["received"] == report["inserted"] == (1 if stop else 2)
    assert report["requested"] == report["received"] + report["unverified"] + report["unavailable"] == 5
    assert report["unverified"] == 2 and "原始响应" not in str(report)
    # 下一次显式刷新重新尝试，已经成功的快照取自缓存，不重复入库。
    calls.clear()
    failure = None
    retried = market.refresh_caps(candidates)
    assert calls == (["BETA", "GAMMA"] if stop else ["BETA"])
    assert retried["received"] == 3 and retried["inserted"] == (2 if stop else 1)
    assert "stopped_on" not in retried and "skipped_after_stop" not in retried


def test_live_cap_stop_with_prior_snapshot_still_reports_partial(monkeypatch, archive, tmp_path):
    as_of = archive.pop("as_of")
    original = radar.get_discovery_radar
    monkeypatch.setattr(radar, "get_discovery_radar", lambda **kw: original(**{**kw, "as_of": as_of}))
    monkeypatch.setattr(market, "_live_directory", lambda: {88: sec._Issuer("Demo", ["DEMO"])})
    monkeypatch.setattr(sec, "_market_quote", lambda *args: ({}, [
        sec._error("market_cache", "read_failed"), sec._error("market", "rate_limited"),
    ]))
    market.import_caps(jsonl(tmp_path / "caps", cap()))
    run = scan.scan_form4(DAY, **archive, refresh_caps=True)
    assert run["collection"]["remaining"] == 0 and run["radar"]["market_cap_filter"]["matched"] == 1
    assert run["status"] == "partial"
    assert run["cap_import"] == {
        "requested": 1, "received": 0, "inserted": 0, "unverified": 0, "unavailable": 1,
        "stopped_on": "rate_limited", "skipped_after_stop": 0,
    }


def test_download_index_transport_and_rate_limit(monkeypatch):
    urls = []
    def fake(session, url, **kwargs):
        urls.append(url)
        assert not kwargs["allow_redirects"] and session.headers["User-Agent"].startswith("Testing/")
        r = requests.Response()
        r.status_code = 200 if url.endswith(".idx") else 429
        r.headers["Retry-After"] = "600"
        r._content = (HEADER + entry(1)).encode()
        r._content_consumed = True
        return r
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")
    monkeypatch.setattr(requests.Session, "get", fake)
    run = scan.scan_form4(DAY)
    assert urls == ["https://www.sec.gov/Archives/edgar/daily-index/2025/QTR4/master.20251223.idx",
                    "https://www.sec.gov/Archives/edgar/data/88/000000008826000001/0000000088-26-000001.txt"]
    assert run["status"] == "partial" and run["collection"]["stopped_on"] == "429"


@pytest.mark.parametrize("status,delay", [(403, ""), (429, ""), (429, "600")])
def test_archive_batch_stops_pending_requests_and_can_resume(monkeypatch, status, delay):
    """第一个请求收到限流时，其余线程仍在进程限速器中等待，不能再发请求或误报失败编号。"""
    calls = []
    payload = HEADER + "".join(entry(i) for i in range(1, 10))
    monkeypatch.setattr(sec, "fetch_sec_master", lambda day: payload.encode())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())

    def fake(session, url, **kwargs):
        calls.append(url.rsplit("/", 1)[1].removesuffix(".txt"))
        r = requests.Response()
        r.status_code = status
        if delay:
            r.headers["Retry-After"] = delay
        r._content = b""
        r._content_consumed = True
        return r

    monkeypatch.setattr(requests.Session, "get", fake)
    result = scan.scan_form4(DAY, refresh_caps=True)
    stats = result["collection"]
    assert len(calls) == 1
    assert result["status"] == "partial" and result["cap_import"] == {}
    assert stats["failed"] == 1 and stats["remaining"] == 9
    assert stats["stopped_on"] == str(status)
    assert stats["failure_examples"] == [{"accession": calls[0], "reason": str(status)}]
    # 仅模拟退避结束后的下一轮，取消标志不得影响新的采集。
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setattr(requests.Session, "get", lambda session, url, **kw: _archive_success(url))
    resumed = scan.scan_form4(DAY, limit=1)["collection"]
    assert resumed["failed"] == 0 and resumed["inserted"] == 1 and resumed["remaining"] == 8


def _archive_success(url):
    r = requests.Response()
    r.status_code = 200
    r._content = body(int(url.rsplit("-", 1)[1].removesuffix(".txt"))).encode()
    r._content_consumed = True
    return r


@pytest.mark.parametrize("status", [403, 429])
def test_archive_batch_keeps_success_already_in_flight(monkeypatch, status):
    # 第一份拒绝和第二份成功的请求都已发出。回复先后不能决定成功原件是否要重下。
    ready = Barrier(2, timeout=6)
    calls = []
    monkeypatch.setattr(sec, "fetch_sec_master", lambda day: (HEADER + entry(1) + entry(2)).encode())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())

    def fake(session, url, **kwargs):
        calls.append(url)
        ready.wait()
        r = _archive_success(url)
        if accession(1) in url:
            r.status_code = status
            r.headers["Retry-After"] = "90"
        return r

    monkeypatch.setattr(requests.Session, "get", fake)
    outcome = scan.scan_form4(DAY, refresh_caps=True)
    stats = outcome["collection"]
    assert len(calls) == 2 and stats["stopped_on"] == str(status)
    assert stats["inserted"] == 1 and stats["remaining"] == 1 and stats["failed"] == 1
    assert outcome["status"] == "partial" and outcome["cap_import"] == {}
    retried = []
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setattr(requests.Session, "get", lambda _, url, **kw: retried.append(url) or _archive_success(url))
    again = scan.scan_form4(DAY)["collection"]
    assert again["remaining"] == 0 and again["already_processed"] == 1 and again["inserted"] == 1
    assert len(retried) == 1 and accession(1) in retried[0]


def test_archive_batch_out_of_order_denial_does_not_try_another_cik(monkeypatch):
    # 编号 1 的第一条路径返回 404 时，编号 2 已经收到 403。不能再尝试编号 1 的另一个主体。
    payload = HEADER + entry(1, 1) + entry(1) + entry(2)
    monkeypatch.setattr(sec, "fetch_sec_master", lambda day: payload.encode())
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")
    ready = Event()
    tried = []
    fetch = sec.fetch_sec_submission

    def staggered(cik, key, *, max_bytes, cancelled):
        tried.append((key, cik))
        if key == accession(1):
            ready.set()
            assert cancelled.wait(6)
            raise sec.SecArchiveError(404, "模拟路径缺失")
        assert ready.wait(6)
        return fetch(cik, key, max_bytes=max_bytes, cancelled=cancelled)

    def denied(session, url, **kwargs):
        r = _archive_success(url)
        r.status_code = 403
        return r

    monkeypatch.setattr(requests.Session, "get", denied)
    monkeypatch.setattr(sec, "fetch_sec_submission", staggered)
    stats = scan.scan_form4(DAY)["collection"]
    assert sorted(tried) == [(accession(1), "0000000001"), (accession(2), "0000000088")]
    assert stats["remaining"] == 2 and stats["failed"] == 1 and stats["stopped_on"] == "403"
    assert stats["failure_examples"] == [{"accession": accession(2), "reason": "403"}]


def test_archive_batch_does_not_retry_rate_limited_master(monkeypatch):
    calls = []
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")

    def limited(session, url, **kwargs):
        calls.append(url)
        r = requests.Response()
        r.status_code = 429
        r._content = b""
        r._content_consumed = True
        return r

    monkeypatch.setattr(requests.Session, "get", limited)
    with pytest.raises(sec.SecArchiveError) as exc:
        scan.scan_form4(DAY)
    assert exc.value.code == 429 and len(calls) == 1 and calls[0].endswith(".idx")


def test_archive_batch_preserves_retry_after_for_next_scan(monkeypatch):
    calls = []
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")

    def limited(session, url, **kwargs):
        calls.append(url)
        r = _archive_success(url)
        r.status_code = 429
        r.headers["Retry-After"] = "600"
        return r

    monkeypatch.setattr(requests.Session, "get", limited)
    with pytest.raises(sec.SecArchiveError) as first:
        scan._download(accession(1), {"88"}, cancelled=Event())
    assert first.value.code == 429
    with pytest.raises(sec.SecArchiveError) as second:
        sec.fetch_sec_master(date.fromisoformat(DAY))
    assert second.value.code == "deadline_exceeded" and len(calls) == 1


def test_archive_batch_can_retry_transient_server_error(monkeypatch):
    calls = []
    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "Testing/1.0 filings@issue642-fixture.dev")
    cancelled = Event()

    def retry(session, url, **kwargs):
        calls.append(url)
        r = _archive_success(url)
        if len(calls) == 1:
            r.status_code = 503
        return r

    monkeypatch.setattr(requests.Session, "get", retry)
    assert scan._download(accession(1), {"88"}, cancelled=cancelled) == body(1).encode()
    assert not cancelled.is_set() and len(calls) == 2 and calls[0] == calls[1]


def test_unconfigured_or_ambiguous_input_does_not_download(archive):
    with pytest.raises(ValueError, match="OPENINVEST_SEC_USER_AGENT"):
        scan.scan_form4(DAY)
    with pytest.raises(ValueError):
        scan.scan_form4(DAY, index=archive["index"])
    assert not radar._database().exists()


@pytest.mark.parametrize("suffix", ["-05:00", "+14:00", "Z"])
def test_xml_date_keeps_declared_calendar_day(suffix):
    _, (row,) = radar._parse(filing(date="2025-12-22" + suffix, filed_at=AT))
    assert row[3] == "2025-12-22"


@pytest.mark.parametrize("value", [
    "2025-12-22+14:01", "2025-12-22-05:60", "2025-12-22T23:59:00Z", "2025-02-29Z", "2025-12-24-05:00",
])
def test_invalid_or_future_transaction_date(value):
    with pytest.raises(ValueError):
        radar._parse(filing(date=value, filed_at=AT))


def add_purchase(raw, day):
    transaction = raw.split("<nonDerivativeTransaction>")[1].split("</nonDerivativeTransaction>")[0]
    extra = "<nonDerivativeTransaction>" + transaction.replace("2025-12-22", day) + "</nonDerivativeTransaction>"
    return raw.replace("</nonDerivativeTable>", extra + "</nonDerivativeTable>")


@pytest.mark.parametrize("verified", [True, False])
def test_future_trade_excludes_whole_filing_once(archive, tmp_path, verified):
    # 已核对原文，交易日却晚于接收日。整份排除，连同之前的正常交易也不能计入。
    if not verified:
        archive.pop("filed_times")
    path = tmp_path / (accession(1) + ".txt")
    path.write_text(add_purchase(body(1), "2025-12-24"), encoding="utf-8")
    first = scan.scan_form4(DAY, **archive)
    counts = first["collection"]
    assert first["status"] == "ok" and counts["failed"] == counts["remaining"] == 0
    assert counts["inserted"] == 1 and counts["no_purchase"] == 2
    assert counts["excluded_future"] == 1 and counts["excluded_future_examples"] == [accession(1)]
    assert not first["radar"]["candidates"]
    with sqlite3.connect(radar._database()) as db:
        row = db.execute("SELECT issuer,filing_day,accepted_at,outcome,basis FROM form4_scans WHERE accession=?",
                         (accession(1),)).fetchone()
        assert row == ("0000000088", DAY, "2025-12-23T21:00:00+00:00", "excluded", "verified" if verified else "observed")
        assert not db.execute("SELECT 1 FROM discovery_candidates WHERE accession=?", (accession(1),)).fetchone()
    path.unlink()
    again = scan.scan_form4(DAY, **archive)["collection"]
    assert again["already_processed"] == 3 and again["excluded_future"] == again["remaining"] == 0


@pytest.mark.parametrize("bad", [
    body(1).replace("2025-12-22", "2025-02-30"),
    body(2).replace("2025-12-22", "2025-12-24"),
    add_purchase(add_purchase(body(1), "2025-12-24"), "2025-02-30"),
    body(1).replace("</transactionCode>", "</transactionCode><transactionCode>S</transactionCode>"),
], ids=["invalid-date", "mismatched-accession", "malformed-after-future", "xml_singletons"])
def test_invalid_date_or_identity_still_requires_retry(archive, tmp_path, bad):
    path = tmp_path / (accession(1) + ".txt")
    path.write_text(bad, encoding="utf-8")
    counts = scan.scan_form4(DAY, **archive)["collection"]
    assert counts["failed"] == counts["remaining"] == 1 and counts["excluded_future"] == 0
    path.write_text(body(1), encoding="utf-8")
    again = scan.scan_form4(DAY, **archive)["collection"]
    assert again["inserted"] == 1 and again["remaining"] == 0


@pytest.mark.parametrize("attachment", [
    "EX-24", "EX-24.1", "EX-24.TXT", "EX-24.HTM", "EX-24.POA", "EX-24.POA SIGNER", "EX-24.EX-24", "GRAPHIC",
])
def test_attachment_is_not_an_extra_purchase(attachment, archive, tmp_path):
    # 真实申报可能带授权书和图片。即使附件里出现另一段 XML，也只能计算主文档。
    extra = f"<DOCUMENT>\n<TYPE>{attachment}\n<TEXT>\n<XML>{filing(7)['xml']}</XML>\n</TEXT>\n</DOCUMENT>"
    raw = body(1).replace("COUNT:\t1", "COUNT:\t2").replace("</SEC-DOCUMENT>", extra + "\n</SEC-DOCUMENT>")
    file = tmp_path / (accession(1) + ".txt")
    file.write_text(raw, encoding="utf-8")
    result = scan.scan_form4(DAY, **archive, caps=jsonl(tmp_path / "caps", cap()))
    assert result["collection"]["remaining"] == 0
    row, = result["radar"]["candidates"]
    assert row["reported_value"] == "420.00" and row["score"] == 2
    file.write_text(raw.replace("<TYPE>" + attachment, "<TYPE>4"), encoding="utf-8")
    with pytest.raises(ValueError, match="唯一"):
        radar.import_edgar_form4(AT, path=file)


@pytest.mark.parametrize("change_owner", [False, True])
def test_joint_form_with_incomplete_index_is_excluded_only_after_identity_check(archive, tmp_path, change_owner):
    # Index lists issuer plus first owner only; primary and header establish a second owner.
    raw = body(1)
    second = raw.split("<reportingOwner>", 1)[1].split("</reportingOwner>", 1)[0]
    second = second.replace("<rptOwnerCik>1</rptOwnerCik>", "<rptOwnerCik>77</rptOwnerCik>")
    assert "<rptOwnerCik>77</rptOwnerCik>" in second
    raw = raw.replace("ISSUER:\n", "REPORTING-OWNER:\n    CENTRAL INDEX KEY: 0000000077\nISSUER:\n")
    raw = raw.replace("</reportingOwner>", "</reportingOwner><reportingOwner>" + second + "</reportingOwner>", 1)
    if change_owner:
        raw = raw.replace("<rptOwnerCik>77</rptOwnerCik>", "<rptOwnerCik>78</rptOwnerCik>")
    path = tmp_path / (accession(1) + ".txt")
    path.write_text(raw, encoding="utf-8")
    counts = scan.scan_form4(DAY, **archive)["collection"]
    if change_owner:
        assert counts["failed"] == counts["remaining"] == 1
        assert counts["joint_excluded"] == 1  # only prefiltered index joint filing
        return
    assert counts["failed"] == counts["remaining"] == 0 and counts["joint_excluded"] == 2
    assert counts["inserted"] == counts["no_purchase"] == 1
    assert counts["original_filings"] == sum(counts[k] for k in (
        "joint_excluded", "already_processed", "inserted", "no_purchase", "remaining",
    ))
    with sqlite3.connect(radar._database()) as db:
        assert db.execute("SELECT outcome FROM form4_scans WHERE accession=?", (accession(1),)).fetchone() == ("excluded",)
        assert not db.execute("SELECT 1 FROM discovery_candidates WHERE accession=?", (accession(1),)).fetchone()
    path.unlink()
    again = scan.scan_form4(DAY, **archive)["collection"]
    assert again["remaining"] == again["failed"] == 0 and again["already_processed"] == 3


def test_repeated_exhibit_type_does_not_block_excluded_receipt(archive, tmp_path):
    # 有的申报仅含 F 类交易，授权书的扩展名重复类型编号，另带两幅图片。
    raw = body(1, "F").replace("COUNT:\t1", "COUNT:\t4")
    extra = "".join(f"<DOCUMENT>\n<TYPE>{kind}\n<TEXT>\nunused\n</TEXT>\n</DOCUMENT>\n"
                    for kind in ("EX-24.EX-24", "GRAPHIC", "GRAPHIC"))
    raw = raw.replace("</SEC-DOCUMENT>", extra + "</SEC-DOCUMENT>")
    path = tmp_path / (accession(1) + ".txt")
    path.write_text(raw, encoding="utf-8")
    result = scan.scan_form4(DAY, **archive)["collection"]
    assert result["remaining"] == 0 and result["inserted"] == 1 and result["no_purchase"] == 2
    assert not radar.get_discovery_radar(as_of=AT)["candidates"]
    path.unlink()
    assert scan.scan_form4(DAY, **archive)["collection"]["already_processed"] == 3


@pytest.mark.parametrize("extra_kind", ["EX-24.EX-25", "EX-24.EX-24.1", "EX-24.-", "EX-24.4/A"])
def test_unknown_hyphenated_attachment_types_are_rejected(extra_kind):
    main = "<DOCUMENT>\n<TYPE>4\n<TEXT><XML><data/></XML></TEXT>\n</DOCUMENT>"
    unknown = f"<DOCUMENT>\n<TYPE>{extra_kind}\n<TEXT>unused</TEXT>\n</DOCUMENT>"
    assert radar._primary_xml(main, "1") == "<data/>"
    with pytest.raises(ValueError, match="唯一"):
        radar._primary_xml(main + unknown, "2")


def test_large_graphic_in_daily_scan(archive, tmp_path):
    (tmp_path / (accession(1) + ".txt")).write_bytes(with_large_image(body(1).encode()))
    result = scan.scan_form4(DAY, **archive)
    assert result["collection"]["inserted"] == 2
    assert result["collection"]["remaining"] == 0


def test_replay_of_results_in_a_new_index_keeps_original_time(archive, tmp_path):
    scan.scan_form4(DAY, **archive)
    delayed = "Last Data Received: Dec 24, 2025\n" + HEADER + entry(3)
    archive["index"].write_text(delayed, encoding="utf8")
    (tmp_path / (accession(3) + ".txt")).unlink()
    stats = scan.scan_form4("2025-12-24", index=archive["index"], filings_dir=tmp_path, as_of=AT)["collection"]
    assert stats["earlier_filing_dates"] == stats["already_processed"] == 1
    assert not stats["failed"] and not stats["remaining"]


def test_late_index_preserves_original_filing_day(archive, tmp_path):
    delayed = "Last Data Received: Dec 24, 2025\n" + HEADER + entry(1)
    archive["index"].write_text(delayed, encoding="utf8")
    scan.scan_form4("2025-12-24", index=archive["index"], filings_dir=tmp_path, as_of=AT)
    with sqlite3.connect(radar._database()) as db:
        assert db.execute("SELECT filing_day FROM form4_scans").fetchone() == (DAY,)


def test_manual_import_cannot_append_to_excluded_filing(archive, tmp_path):
    scan.scan_form4(DAY, **archive)
    # 索引已经核对该编号为行权，后续手工导入不能把它改为买入。
    path = tmp_path / (accession(3) + ".txt")
    path.write_text(body(3), encoding="utf8")
    with pytest.raises(ValueError, match="已有回执"):
        radar.import_edgar_form4(AT, path=path)
    with sqlite3.connect(radar._database()) as db:
        assert not db.execute("SELECT 1 FROM discovery_candidates WHERE accession=?", (accession(3),)).fetchone()


def test_first_seen_without_external_times_never_claims_verified_filing(monkeypatch, archive):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2025-12-24T20:01:01+00:00").astimezone(tz)

    monkeypatch.setattr(scan, "datetime", Clock)
    del archive["filed_times"]
    scan.scan_form4(DAY, **archive)
    assert not radar.get_discovery_radar(as_of="2025-12-24T20:01:00Z")["candidates"]
    row, = radar.get_discovery_radar(as_of="2025-12-24T20:01:01Z")["candidates"]
    for evidence in row["evidence"]:
        assert "filed_at" not in evidence and evidence["observed_at"].startswith("2025-12-24T20:01:01")


@pytest.mark.parametrize("changed", [
    entry(1, 99), entry(1) + entry(1, 99), entry(1, stamp="20251222"),
    entry(3, stamp="20251222"), entry(3, 99) + entry(3, 100),
])
def test_resume_rechecks_identity_and_original_day(archive, tmp_path, changed):
    scan.scan_form4(DAY, **archive)
    old = radar._database().read_bytes()
    # 新索引里的同一编号不能换主体或修改申报日。检查失败时连附带市值也不落库。
    archive["index"].write_text("Last Data Received: Dec 24, 2025\n" + HEADER + changed, encoding="utf8")
    caps = jsonl(tmp_path / "caps.jsonl", cap())
    with pytest.raises(ValueError, match="冲突"):
        scan.scan_form4("2025-12-24", index=archive["index"], filings_dir=tmp_path, caps=caps)
    assert radar._database().read_bytes() == old


def test_resume_accepts_only_buyer_in_reissued_index(archive, tmp_path):
    scan.scan_form4(DAY, **archive)
    archive["index"].write_text("Last Data Received: Dec 24, 2025\n" + HEADER + entry(1, 1), encoding="utf8")
    result = scan.scan_form4("2025-12-24", index=archive["index"], filings_dir=tmp_path)
    assert result["collection"]["already_processed"] == 1
    assert result["collection"]["inserted"] == 0


@pytest.mark.parametrize("broken", [
    "DELETE FROM discovery_candidates WHERE seq=0",
    "UPDATE form4_scans SET visible_at='2025-12-23T21:01:00.000000+00:00'",
    "UPDATE form4_scans SET outcome='excluded'",
])
def test_resume_fails_closed_on_inconsistent_records(archive, tmp_path, broken):
    scan.scan_form4(DAY, **archive)
    with sqlite3.connect(radar._database()) as db:
        db.execute(broken)
    with pytest.raises(ValueError, match="冲突"):
        scan.scan_form4(DAY, index=archive["index"], filings_dir=tmp_path)


def test_bad_file_times_cannot_override_existing_records(archive):
    scan.scan_form4(DAY, **archive)
    times = archive["filed_times"]
    for invalid in [
        {"accession": accession(1), "filed_at": AT},
        {"accession": accession(4), "filed_at": AT},
        {"accession": accession(2), "filed_at": "2025-12-23"},
    ]:
        jsonl(times, invalid)
        with pytest.raises(ValueError):
            scan.scan_form4(DAY, **archive)
    assert radar.get_discovery_radar(as_of=AT)["candidates"][0]["score"] == 2


@pytest.mark.parametrize("status,expected", [(404, 2), (403, 1), (429, 1)])
def test_secondary_archive_path_for_missing_files_only(monkeypatch, status, expected):
    tried = []
    def fetch(cik, key, *, max_bytes, cancelled=None):
        tried.append(cik)
        raise sec.SecArchiveError(status, "模拟下载响应")
    monkeypatch.setattr(sec, "fetch_sec_submission", fetch)
    with pytest.raises(sec.SecArchiveError):
        scan._download(accession(1), {"1", "88"})
    assert len(tried) == expected


def test_connection_failure_is_retried_without_reloading_successes(monkeypatch, archive):
    requested = []
    payload = archive["index"].read_bytes()
    monkeypatch.setattr(sec, "fetch_sec_master", lambda day: payload)

    def download(key, ids, *, cancelled):
        requested.append(key)
        if key == accession(1):
            raise sec.SecArchiveError("transport_error", "模拟连接中断")
        return body(int(key[-1])).encode()

    monkeypatch.setattr(scan, "_download", download)
    result = scan.scan_form4(DAY, as_of=AT, filed_times=archive["filed_times"])
    assert result["collection"]["remaining"] == 1 and result["collection"]["inserted"] == 2
    assert len(requested) == 3
    requested.clear()
    monkeypatch.setattr(scan, "_download", lambda key, ids, *, cancelled: requested.append(key) or body(1).encode())
    result = scan.scan_form4(DAY, as_of=AT, filed_times=archive["filed_times"])
    assert not result["collection"]["remaining"] and requested == [accession(1)]


def test_consecutive_failures_stop_before_full_market_is_requested(monkeypatch):
    payload = HEADER + "".join(entry(i) for i in range(1, 20))
    monkeypatch.setattr(sec, "fetch_sec_master", lambda day: payload.encode())
    def offline(key, ids, *, cancelled):
        raise sec.SecArchiveError("transport_error", "模拟离线")
    monkeypatch.setattr(scan, "_download", offline)
    result = scan.scan_form4(DAY)["collection"]
    assert result["stopped_on"] == "transport_error" and result["failed"] == 3
    assert result["remaining"] == 19


def test_late_disclosures_outside_trading_window_are_not_clusters(archive, tmp_path):
    original = body(1).replace("2025-12-22", "2025-12-16")
    (tmp_path / (accession(1) + ".txt")).write_text(original, encoding="utf-8")
    result = scan.scan_form4(DAY, **archive, caps=jsonl(tmp_path / "caps", cap()))
    assert result["collection"]["inserted"] == 2
    assert not result["radar"]["candidates"]
    assert len(radar.get_discovery_radar(as_of=AT, window_days=8)["candidates"]) == 1


def test_missing_cap_is_a_partial_cli_result(archive, tmp_path, monkeypatch, capfd):
    from openinvest import cli
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "scan-form4", DAY, "--index", str(archive["index"]), "--filings-dir", str(tmp_path),
        "--filed-times", str(archive["filed_times"]), "--as-of", AT,
    ])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    response = json.loads(capfd.readouterr().out)
    assert exc.value.code == 2 and response["status"] == "partial"
    assert response["radar"]["market_cap_filter"]["missing"] == 1


def archived_master(archive, folder, **changes):
    path = folder / (DAY + ".idx.gz")
    data = (b"Daily Index of EDGAR Dissemination Feed\nLast Data Received: Dec 23, 2025\n"
            + archive["index"].read_bytes())
    path.write_bytes(gzip.compress(data))
    info = {"date": DAY, "last_modified": "2025-12-24T03:33:10Z", "listing_timezone": "America/New_York",
            "listing_time": "12/23/2025 10:33:10 PM", "sha256": hashlib.sha256(data).hexdigest(),
            "url": "https://www.sec.gov/Archives/edgar/daily-index/2025/QTR4/master.20251223.idx"}
    path.with_suffix(".json").write_text(json.dumps({**info, **changes}), encoding="utf-8")
    return path


@pytest.mark.parametrize("index", [False, True])
def test_bounded_gzip_does_not_reserve_the_file_limit(archive, tmp_path, monkeypatch, index):
    # 即便只有一小段内容，向 gzip 索取整个上限也会按上限分配解压缓冲区。
    master = archived_master(archive, tmp_path)
    raw = body(4).encode()
    (tmp_path / (accession(4) + ".txt.gz")).write_bytes(gzip.compress(raw))
    read = gzip.GzipFile.read
    sizes = []

    def tracked(stream, size=-1):
        sizes.append(size)
        return read(stream, size)

    monkeypatch.setattr(gzip.GzipFile, "read", tracked)
    if index:
        assert scan.read_index(master)[2].endswith(archive["index"].read_bytes())
    else:
        assert scan.read_submission(tmp_path, accession(4)) == raw
    assert sizes and all(0 < n <= 64 * 1024 for n in sizes)


@pytest.mark.parametrize("suffix", ["exact", "excess", "checksum", "truncated"])
def test_bounded_gzip_checks_last_byte_and_members(tmp_path, monkeypatch, suffix):
    # 两段拼接后刚好到上限，仍须尝试再读一字节以核对尾部与后续成员。
    payload = b"x" * (128 * 1024)
    monkeypatch.setattr(radar, "MAX_SUBMISSION", len(payload))
    path = tmp_path / (accession(1) + ".txt.gz")
    data = gzip.compress(payload[:100]) + gzip.compress(payload[100:])
    if suffix == "excess":
        data += gzip.compress(b"!")
    elif suffix == "checksum":
        data = data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
    elif suffix == "truncated":
        data = data[:-1]
    path.write_bytes(data)
    if suffix == "exact":
        assert scan.read_submission(tmp_path, accession(1)) == payload
    else:
        with pytest.raises(ValueError, match="超过" if suffix == "excess" else "损坏"):
            scan.read_submission(tmp_path, accession(1))


@pytest.mark.parametrize("mode", ["scan", "import"])
def test_bounded_plain_short_reads_do_not_truncate_an_original(tmp_path, monkeypatch, mode):
    from io import BytesIO

    path = tmp_path / (accession(1) + ".txt")
    original = body(1).encode()
    path.write_bytes(original)
    real_open = type(path).open
    requested = []

    class PartialFile(BytesIO):
        def read(self, size=-1):
            requested.append(size)
            return super().read(min(size, 127))

    def short_file(current, *args, **kwargs):
        if current == path:
            return PartialFile(original)
        return real_open(current, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", short_file)
    if mode == "import":
        assert radar.import_edgar_form4(AT, path=path)["inserted_filings"] == 1
    else:
        assert scan.read_submission(tmp_path, accession(1)) == original
    assert requested and all(0 < n <= 64 * 1024 for n in requested)


@pytest.mark.parametrize("extra", [
    '"market_cap_usd":15000000000', '"observed_at":"2025-12-25T21:00:00Z"',
    '"issuer_cik":"19"', '"currency":"CAD"', '"symbol":"DEMO"',
])
def test_unique_json_cap_fields_roll_back_the_batch(tmp_path, extra):
    path = tmp_path / "caps.jsonl"
    first = json.dumps(cap(observed_at=AT))
    path.write_text(first + "\n{" + extra + "," + json.dumps(cap())[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 行"):
        market.import_caps(path)
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT COUNT(*) FROM form4_caps").fetchone() == (0,)


@pytest.mark.parametrize("location", ["clock", "last_modified", "sha256", "url"])
def test_unique_json_index_and_clock_fields_checked_before_caps(archive, tmp_path, location):
    # 冲突字段在同一行的前面，后面的看似正确值不能替它通过核对。
    if location == "clock":
        path, field = archive["filed_times"], "filed_at"
    else:
        archive["index_archive"] = archived_master(archive, tmp_path)
        del archive["index"]
        path, field = archive["index_archive"].with_suffix(".json"), location
    content = path.read_text(encoding="utf-8")
    path.write_text('{"' + field + '":"bad",' + content[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="重复|唯一"):
        scan.scan_form4(DAY, **archive, caps=jsonl(tmp_path / "caps", cap()))
    assert not radar._database().exists()


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("received", ["2025-12-23T21:10:01Z", "2025-12-23", None])
def test_invalid_declared_acceptance_precedes_cap_import(archive, tmp_path, received, archived):
    if archived:
        archive["index_archive"] = archived_master(archive, tmp_path)
        del archive["index"]
    jsonl(archive["filed_times"], {"accession": accession(1), "filed_at": BEFORE, "accepted_at": received})
    with pytest.raises(ValueError, match="公开时间"):
        scan.scan_form4(DAY, caps=jsonl(tmp_path / "caps", cap()), **archive)
    assert not radar._database().exists()


@pytest.mark.parametrize("number", [1, 3])
def test_declared_acceptance_checked_for_new_and_existing_receipts(archive, tmp_path, number):
    # 两个时间都在公开之前，但只有一个与原始文件头相符。排除回执与买入回执同样核对。
    good = {"accession": accession(number), "filed_at": AT, "accepted_at": "2025-12-23T16:00:00-05:00"}
    bad = {**good, "accepted_at": "2025-12-23T21:00:01Z"}
    jsonl(archive["filed_times"], bad)
    first = scan.scan_form4(DAY, **archive)["collection"]
    assert first["failed"] == first["remaining"] == 1 and first["verified"] == 0
    assert first["failure_examples"][0]["accession"] == accession(number)
    jsonl(archive["filed_times"], good)
    retry = scan.scan_form4(DAY, **archive)["collection"]
    assert retry["verified"] == 1 and retry["remaining"] == 0
    assert scan.scan_form4(DAY, **archive)["collection"]["already_processed"] == 3
    jsonl(archive["filed_times"], bad)
    with pytest.raises(ValueError, match="接收时刻"):
        scan.scan_form4(DAY, caps=jsonl(tmp_path / "caps", cap()), **archive)
    with closing(sqlite3.connect(radar._database())) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='form4_caps'").fetchone()


def test_archived_index_never_becomes_verified_or_visible_early(archive, tmp_path, monkeypatch, capfd):
    from openinvest import cli
    from openinvest.services.form4_backtest import signals

    path = archived_master(archive, tmp_path)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "scan-form4", DAY, "--index-archive", str(path), "--filings-dir", str(tmp_path),
        "--as-of", "2025-12-24T03:33:10Z", "--caps", str(jsonl(tmp_path / "caps", cap())),
    ])
    cli.main()
    result = json.loads(capfd.readouterr().out)
    assert result["status"] == "ok" and result["index_source"] == "local_archive"
    counts = result["collection"]
    assert counts["indexed"] == 3 and counts["verified"] == counts["observed_only"] == 0
    assert counts["joint_excluded"] == counts["amendments_excluded"] == counts["no_purchase"] == 1
    assert not radar.get_discovery_radar(as_of="2025-12-24T03:33:09Z")["candidates"]
    day = date.fromisoformat(DAY)
    assert signals(day, day) == ([], {"indexed": 2})
    events, _ = signals(day, day, allow_index_times=True)
    assert len(events) == 1 and events[0]["signal_day"] == DAY
    assert all(set(x) == {"indexed_at", "url"} for x in events[0]["evidence"])
    assert events[0]["evidence"] == result["radar"]["candidates"][0]["evidence"]


def test_archived_mixed_clocks_resume_without_originals(archive, tmp_path):
    from openinvest.services.form4_backtest import signals

    path = archived_master(archive, tmp_path)
    times = jsonl(tmp_path / "one", {"accession": accession(1), "filed_at": AT})
    args = {"filings_dir": tmp_path, "index_archive": path, "filed_times": times}
    first = scan.scan_form4(DAY, **args, limit=1)["collection"]
    assert first["verified"] == 1 and first["indexed"] == 0 and first["remaining"] == 2
    rest = scan.scan_form4(DAY, **args)["collection"]
    assert rest["already_processed"] == 1 and rest["indexed"] == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    again = scan.scan_form4(DAY, filings_dir=empty, index_archive=path)["collection"]
    assert again["already_processed"] == 3 and not again["remaining"] and not again["failed"]
    day = date.fromisoformat(DAY)
    assert signals(day, day) == ([], {"verified": 1, "indexed": 1})
    assert len(signals(day, day, allow_index_times=True)[0]) == 1


@pytest.mark.parametrize("bad", ["stamp", "sha", "day", "url", "missing", "array", "short", "plain", "refresh"])
def test_archived_index_invalid_before_any_write(archive, tmp_path, bad):
    path = archived_master(archive, tmp_path, **{
        "stamp": {"listing_time": "12/23/2025 10:33:11 PM"}, "sha": {"sha256": "0" * 64},
        "url": {"url": "https://example.invalid/idx"},
    }.get(bad, {}))
    if bad in {"missing", "array"}:
        path.with_suffix(".json").write_text("{}" if bad == "missing" else "[]", encoding="utf-8")
    if bad == "short":
        path.write_bytes(path.read_bytes()[:15])
    with pytest.raises(ValueError):
        scan.scan_form4("2025-12-24" if bad == "day" else DAY, index_archive=path, filings_dir=tmp_path,
                        index=archive["index"] if bad == "plain" else None, refresh_caps=bad == "refresh")
    assert not radar._database().exists()


def test_archived_index_rejects_observed_history_before_caps(archive, tmp_path):
    scan.scan_form4(DAY, index=archive["index"], filings_dir=tmp_path, limit=1)
    before = radar._database().read_bytes()
    with pytest.raises(ValueError, match="独立"):
        scan.scan_form4(DAY, index_archive=archived_master(archive, tmp_path), filings_dir=tmp_path,
                        caps=jsonl(tmp_path / "caps", cap()))
    assert radar._database().read_bytes() == before


@pytest.mark.parametrize("stamp", ["2025-12-24T03:33:11Z", "2025-12-23T04:00:00Z"])
def test_archived_verified_time_outside_known_bounds(archive, tmp_path, stamp):
    path = archived_master(archive, tmp_path)
    times = jsonl(tmp_path / "one", {"accession": accession(2), "filed_at": stamp})
    with pytest.raises(ValueError, match="时间"):
        scan.scan_form4(DAY, index_archive=path, filings_dir=tmp_path, filed_times=times,
                        caps=jsonl(tmp_path / "caps", cap()))
    assert not radar._database().exists()


def test_archived_rejects_conflicting_earlier_index(archive, tmp_path):
    path = archived_master(archive, tmp_path)
    scan.scan_form4(DAY, index_archive=path, filings_dir=tmp_path, limit=1)
    before = radar._database().read_bytes()
    archived_master(archive, tmp_path, last_modified="2025-12-24T03:33:09Z", listing_time="12/23/2025 10:33:09 PM")
    with pytest.raises(ValueError, match="独立"):
        scan.scan_form4(DAY, index_archive=path, filings_dir=tmp_path)
    assert radar._database().read_bytes() == before


def test_archived_requires_original_receipt_not_just_jsonl(archive, tmp_path):
    path = archived_master(archive, tmp_path)
    radar.import_form4(jsonl(tmp_path / "manual", filing(1, owner=1, date="2025-12-22", filed_at=AT)))
    with pytest.raises(ValueError, match="独立"):
        scan.scan_form4(DAY, index_archive=path, filings_dir=tmp_path)


def test_archived_compressed_originals_retry_ambiguous_and_damaged(archive, tmp_path):
    path = archived_master(archive, tmp_path)
    folder = tmp_path / "compressed"
    folder.mkdir()
    for i in (1, 2):
        (folder / (accession(i) + ".txt.gz")).write_bytes(gzip.compress(body(i).encode()))
    (folder / (accession(2) + ".txt")).write_bytes(body(2).encode())
    (folder / (accession(3) + ".txt.gz")).write_bytes(gzip.compress(body(3).encode())[:-12])
    first = scan.scan_form4(DAY, index_archive=path, filings_dir=folder)["collection"]
    assert first["inserted"] == first["indexed"] == 1
    assert first["remaining"] == first["failed"] == 2
    assert {e["accession"] for e in first["failure_examples"]} == {accession(2), accession(3)}
    rest = scan.scan_form4(DAY, index_archive=path, filings_dir=tmp_path)["collection"]
    assert rest["remaining"] == 0 and rest["already_processed"] == 1 and rest["indexed"] == 2


@pytest.mark.parametrize("mode", ["INVEST_ADVISORY_MODE", "INVEST_API_BASE"])
def test_cli_access_modes(monkeypatch, capfd, mode):
    from openinvest import cli
    monkeypatch.setenv(mode, "1" if mode == "INVEST_ADVISORY_MODE" else "https://example.invalid")
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "scan-form4", DAY])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1 and not radar._database().exists()


def test_cli_and_mcp_read_same_snapshot(archive, tmp_path, monkeypatch, capfd):
    from openinvest import cli
    from openinvest.connectors.mcp_server import get_discovery_radar
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "scan-form4", DAY, "--index", str(archive["index"]), "--filings-dir", str(tmp_path),
        "--filed-times", str(archive["filed_times"]), "--as-of", AT, "--caps", str(jsonl(tmp_path/"caps", cap())),
    ])
    cli.main()
    expected = json.loads(capfd.readouterr().out)["radar"]
    assert get_discovery_radar(as_of=AT, min_cap_usd=market.MIN_CAP, max_cap_usd=market.MAX_CAP) == expected


def test_original_digest_includes_daily_exclusions_and_survives_resume(archive, tmp_path):
    scan.scan_form4(DAY, **archive)
    with closing(sqlite3.connect(radar._database())) as db:
        actual = dict(db.execute("SELECT accession,sha256 FROM form4_originals"))
    assert actual == {
        accession(i): hashlib.sha256(body(i, "M" if i == 3 else "P").encode()).hexdigest()
        for i in (1, 2, 3)
    }
    path = tmp_path / (accession(3) + ".txt")
    path.write_bytes(path.read_bytes().replace(b"form4.xml", b"updated.xml"))
    # 断点续采只跳过已处理编号，不能用后来的文件重写原件依据。
    scan.scan_form4(DAY, **archive)
    with pytest.raises(ValueError, match="原件.*摘要"):
        radar.import_edgar_form4(AT, path=path)
