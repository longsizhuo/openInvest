"""仅使用合成申报和复权价，测试跨日窗口、收益端点与缺报处理。"""
from __future__ import annotations

import gzip
import hashlib
import json
import sys
import zipfile
from datetime import date, timedelta

import pytest
import requests

from openinvest.calc.discovery_returns import distribution
from openinvest.services import discovery_radar as radar
from openinvest.services import form4_backtest as replay
from openinvest.services import form4_market as market
from tests.test_discovery_radar import filing

DAY = date(2024, 1, 4)
LAST = date(2024, 4, 10)
TIME = "2024-01-05T03:59:59Z"
BEFORE = "2024-01-04T21:00:00Z"


def paper(i, owner, stamp=TIME, trade_day="2024-01-03"):
    return filing(i, owner, date=trade_day, filed_at=stamp)


def save(*rows):
    path = radar.INVEST_ROOT / "submissions.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    radar.import_form4(path)


def cap(value=300_000_000, timestamp=BEFORE, **kw):
    return {"issuer_cik": "88", "symbol": "DEMO", "observed_at": timestamp, "market_cap_usd": value,
            "currency": "USD", "source": "test", **kw}


def snapshots(path, *items):
    path.write_text("".join(json.dumps(item) + "\n" for item in items))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(radar, "INVEST_ROOT", tmp_path)
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    monkeypatch.delenv("INVEST_API_BASE", raising=False)
    monkeypatch.setattr(requests.Session, "get", lambda *a, **k: pytest.fail("测试不应联网"))


@pytest.fixture
def data(tmp_path):
    calendar, prices, caps = (tmp_path / s for s in ("sessions.txt", "prices.csv", "caps.jsonl"))
    d = DAY
    dates = []
    while d <= LAST:
        if d.weekday() < 5 and str(d) not in {"2024-01-15", "2024-02-19", "2024-03-29"}:
            dates.append(str(d))
        d += timedelta(days=1)
    calendar.write_text("\n".join(dates))
    prices.write_text(
        "date,issuer_cik,symbol,adj_close_usd\n"
        "2024-01-04,88,DEMO,1\n2024-01-04,,IWM,500\n"
        "2024-01-05,88,DEMO,100\n2024-01-05,,IWM,50\n"
        "2024-02-05,88,DEMO,110\n2024-02-05,,IWM,51\n"
        "2024-02-06,88,DEMO,999\n2024-02-06,,IWM,49\n"
        "2024-04-04,88,DEMO,80\n2024-04-04,,IWM,55\n"
    )
    snapshots(caps, cap(), cap(1, "2024-01-05T05:00:00Z"))
    save(paper(1, 1), paper(2, 2), paper(3, 2))
    return dict(start=DAY, end=DAY + timedelta(days=6), as_of=LAST, sessions=calendar, prices=prices,
                caps=caps, details=True)


@pytest.mark.parametrize(("code", "other"), [("DEMO", "DEMO"), ("CLASS.A", "CLASS-A")])
@pytest.mark.parametrize("reverse", [True, False])
def test_prices_reject_simultaneous_issuers(data, code, other, reverse):
    # 历史代码可以先后复用，但同一证券同一天的收盘价不能同时归属两个发行人。
    lines = [f"2024-01-08,88,{code},7\n", f"2024-01-08,99,{other},7\n"]
    with data["prices"].open("a", encoding="utf-8") as output:
        output.writelines(lines[::-1] if reverse else lines)
    with pytest.raises(ValueError, match="多个发行人"):
        replay.backtest_form4(**data)


def test_prices_allow_code_reuse_on_separate_days(data):
    before = replay.backtest_form4(**data)
    with data["prices"].open("a", encoding="utf-8") as output:
        output.write("2024-01-08,99,DEMO,7\n2024-01-08,88,DEMO.A,1\n2024-01-08,77,DEMO.B,8\n")
        output.write("2024-01-05,88,IWM,2\n2024-04-11,99,DEMO,7\n2024-04-11,88,DEMO,99\n")
    assert replay.backtest_form4(**data) == before


@pytest.mark.parametrize("all_caps", [True, False])
def test_conflicting_symbols_do_not_pick_the_last_filing(data, all_caps):
    # 同一发行人有两种申报代码。最后一笔恰好有完整报价，也不能据此替整组选择证券。
    save(filing(4, 3, symbol="OTHER", date="2024-01-03", filed_at=BEFORE))
    if all_caps:
        data.pop("caps")
    result = replay.backtest_form4(**data, all_caps=all_caps)
    assert result["signals"] == 1 and result["selected"] == 0
    assert result["cap_status_counts"] == {"ambiguous_symbol": 1}
    event, = result["events"]
    assert event["symbol"] is None and event["reported_symbols"] == ["DEMO", "OTHER"]
    assert event["score"] == 3 and len(event["evidence"]) == 4
    assert "entry_day" not in event and "market_cap_usd" not in event
    assert all(item["n"] == 0 for item in result["horizons"].values())


def test_conflicting_symbols_never_request_quotes(data, monkeypatch):
    save(filing(4, 3, symbol="OTHER", date="2024-01-03", filed_at=BEFORE))
    result = radar.get_discovery_radar(as_of=TIME)
    event, = result["candidates"]
    assert event["symbol"] is None and event["reported_symbols"] == ["DEMO", "OTHER"]
    monkeypatch.setattr(market, "_live_directory", lambda: pytest.fail("代码不唯一时不应外查"))
    assert market.refresh_caps(result["candidates"])["unverified"] == 1
    for with_caps in (False, True):
        if with_caps:
            market.import_caps(data["caps"])
        view = radar.get_discovery_radar(as_of=TIME, min_cap_usd=1)
        assert view["candidates"] == []
        assert view["market_cap_filter"]["ambiguous_symbol"] == 1
        assert view["market_cap_filter"]["missing"] == 0


def test_signal_event_return_and_calendar_alignment(data):
    result = replay.backtest_form4(**data)
    assert result["selected"] == result["signals"] == 1
    row, = result["events"]
    assert row["signal_day"] == "2024-01-04" and row["entry_day"] == "2024-01-05"
    assert row["market_cap_usd"] == 300_000_000 and row["score"] == 2
    assert row["30d"]["exit_day"] == "2024-02-05"
    assert row["30d"]["excess_pp"] == pytest.approx(8)
    assert row["90d"]["exit_day"] == "2024-04-04"
    assert row["90d"]["excess_pp"] == pytest.approx(-30)
    for key in ("30d", "90d"):
        assert result["horizons"][key]["n"] == 1
        assert result["horizons"][key]["positive_excess_pct"] is None
        assert result["horizons"][key]["estimate_scope"] == "event_weighted_complete_cases"
        assert result["horizons"][key]["independence_assumed"] is False
        assert result["horizons"][key]["matured_price_coverage_pct"] == 100
    assert result["calendar_validation"] == "supplied_sessions_structural_only"


def test_lookahead_warmup_and_multiple_episodes(data):
    assert not replay.signals(DAY - timedelta(days=2), DAY - timedelta(days=1))[0]
    assert not replay.signals(DAY + timedelta(days=1), DAY + timedelta(days=8))[0]
    save(paper(4, 1, "2024-01-16T20:30:00Z", "2024-01-16"), paper(5, 2, "2024-01-17T20:30:00Z", "2024-01-16"))
    rows, _ = replay.signals(DAY, date(2024, 2, 1))
    assert [e["signal_day"] for e in rows] == ["2024-01-04", "2024-01-17"]
    assert not replay.signals(DAY, LAST, min_score=3)[0]


def test_observation_never_available_for_backtest():
    for i in (1, 2):
        record = paper(i, i)
        issuer, rows = radar._parse(record)
        receipt = radar._Receipt(record["accession"], DAY.isoformat(), issuer, rows[0][2], "observed", "", "eligible")
        radar._store([(receipt, rows)])
    assert radar.get_discovery_radar(as_of=TIME)["candidates"]
    assert replay.signals(DAY, LAST, allow_index_times=True) == ([], {"observed": 2})


@pytest.mark.parametrize("snapshot,reason", [
    (cap(299_999_999), "below_min"), (cap(10_000_000_000), "at_or_above_max"),
    (cap(9_999_999_999), "matched"), (cap(issuer_cik="55"), "missing"),
    (cap(symbol="AAA"), "missing"), (cap(timestamp="2024-01-05T05:00:00Z"), "missing"),
    (cap(timestamp="2024-01-04T04:59:59Z"), "stale"),
    (cap(timestamp="2024-01-04T05:00:00Z"), "matched"),
])
def test_time_and_size_filter(data, snapshot, reason):
    snapshots(data["caps"], snapshot)
    result = replay.backtest_form4(**data)
    assert result["cap_status_counts"] == {reason: 1}
    assert result["horizons"]["30d"]["n"] == int(reason == "matched")


@pytest.mark.parametrize("field", ["DEMO", "IWM"])
@pytest.mark.parametrize("day,label", [("2024-01-05", "entry"), ("2024-02-05", "exit")])
def test_missing_endpoint_is_not_shifted_to_next_trading_day(data, day, label, field):
    path = data["prices"]
    path.write_text("\n".join(line for line in path.read_text().splitlines() if not (day in line and field in line)))
    result = replay.backtest_form4(**data)
    source = "asset" if field == "DEMO" else "benchmark"
    assert result["horizons"]["30d"]["status_counts"] == {f"missing_{source}_{label}": 1}
    assert result["horizons"]["30d"]["matured_events"] == 1
    assert result["horizons"]["30d"]["missing_price_events"] == 1
    assert result["horizons"]["30d"]["matured_price_coverage_pct"] == 0
    assert result["horizons"]["90d"]["n"] == int(label == "exit")


def test_partial_maturity_and_holiday(data):
    data["as_of"] = date(2024, 2, 5)
    report = replay.backtest_form4(**data)
    assert report["horizons"]["30d"]["n"] == 1
    assert report["events"][0]["90d"] == {"status": "not_mature"}
    data["as_of"] -= timedelta(days=1)
    assert replay.backtest_form4(**data)["events"][0]["30d"] == {"status": "not_mature"}


@pytest.mark.parametrize("row", ["2024-01-05,88,DEMO,102", "2024-01-06,88,DEMO,50", "2024-01-05,1,TEST,nan",
                                 "2024-01-05,1,TEST,inf", "2024-01-05,1,TEST,0", "2024-01-05,1,TEST,-1"])
def test_unusable_or_duplicate_quotes_rejected(data, row):
    with data["prices"].open("a") as out:
        out.write(row + "\n")
    with pytest.raises(ValueError):
        replay.backtest_form4(**data)


def test_invalid_inputs_fail_closed(data):
    snapshots(data["caps"], cap(), cap(1))
    with pytest.raises(ValueError, match="冲突"):
        replay.backtest_form4(**data)
    data["caps"] = None
    with pytest.raises(ValueError, match="市值"):
        replay.backtest_form4(**data)
    data["all_caps"] = True
    assert replay.backtest_form4(**data)["selected"] == 1
    data["sessions"].write_text("2024-01-01\n2024-01-01\n")
    with pytest.raises(ValueError, match="日历"):
        replay.backtest_form4(**data)


def test_quantiles_coverage_and_win_rate():
    rows = [{"issuer_cik": str(i // 2), "30d": {"status": "ok", "asset_pct": i, "benchmark_pct": 10,
            "excess_pp": i - 10}} for i in range(30)]
    rows.append({"issuer_cik": "16", "30d": {"status": "not_mature"}})
    report = distribution(rows, 30)
    assert (report["events"], report["n"], report["issuers"]) == (31, 30, 15)
    assert report["mean_excess_pp"] == report["quantiles_pp"]["p50"] == 4.5
    assert report["quantiles_pp"]["p10"] == pytest.approx(-7.1)
    assert report["positive_excess_pct"] == pytest.approx(100 * 19 / 30)


@pytest.mark.parametrize("mode", ["local", "INVEST_API_BASE", "INVEST_ADVISORY_MODE"])
def test_offline_cli(data, mode, monkeypatch, capfd):
    from openinvest import cli
    if mode != "local":
        monkeypatch.setenv(mode, "1" if mode == "INVEST_ADVISORY_MODE" else "https://example.invalid")
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "backtest-form4", "--start", str(DAY), "--end", str(DAY), "--as-of", str(LAST),
        "--prices", str(data["prices"]), "--caps", str(data["caps"]), "--sessions", str(data["sessions"]),
    ])
    if mode != "local":
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
    else:
        cli.main()
        result = json.loads(capfd.readouterr().out)
        assert "events" not in result and result["horizons"]["30d"]["n"] == 1


def amendment_files(folder, *, stamp="2024-01-05T04:59:59Z", owner=1, original="04-JAN-2024",
                    indexed_owner=None, include_form=True, include_index=True):
    filing_id = "0000000088-24-000091"
    quarter = folder / "amendments.zip"
    with zipfile.ZipFile(quarter, "w") as z:
        header = "ACCESSION_NUMBER\tDOCUMENT_TYPE\tFILING_DATE\tISSUERCIK\tDATE_OF_ORIG_SUB\n"
        owners = "ACCESSION_NUMBER\tRPTOWNERCIK\n"
        if include_form:
            header += f"{filing_id}\t4/A\t04-JAN-2024\t88\t{original}\n"
            owners += f"{filing_id}\t{owner}\n"
        z.writestr("SUBMISSION.tsv", header)
        z.writestr("REPORTINGOWNER.tsv", owners)
    body = ("Description: Daily Index of EDGAR Dissemination Feed\nLast Data Received: Jan 4, 2024\n"
            "CIK|Company Name|Form Type|Date Filed|File Name\n"
            "88|Company|4|20240104|edgar/data/88/0000000088-24-000001.txt\n")
    if include_index:
        for cik in (88, indexed_owner or owner):
            body += f"{cik}|Company|4/A|20240104|edgar/data/{cik}/{filing_id}.txt\n"
    path = folder / "2024-01-04.idx.gz"
    path.write_bytes(gzip.compress(body.encode()))
    path.with_suffix(".json").write_text(json.dumps({
        "date": str(DAY), "last_modified": stamp, "sha256": hashlib.sha256(body.encode()).hexdigest(),
        "url": "https://www.sec.gov/Archives/edgar/daily-index/2024/QTR1/master.20240104.idx",
    }))
    return {"allow_index_times": True, "amendment_quarters": [quarter], "index_dir": folder}


@pytest.fixture
def indexed(data, tmp_path, monkeypatch):
    # 同日两位买家，其中一位有两份原始申报。两天后第三位买家出现。
    monkeypatch.setattr(radar, "INVEST_ROOT", tmp_path / "indexed")
    batch = []
    for n, buyer in enumerate((1, 2, 2, 3), 1):
        filed = DAY + timedelta(days=2 if buyer == 3 else 0)
        when = f"{filed}T23:00:00.000000+00:00"
        key = f"0000000088-24-{n:06}"
        holder = radar._Receipt(key, str(filed), "0000000088", when, "indexed", "", "eligible")
        row = (key, 0, when, str(filed), holder.issuer, "DEMO", str(buyer).zfill(10), "12")
        batch.append((holder, [row]))
    radar._store(batch)
    return {**data, "caps": None, "all_caps": True}


def test_amendment_comparison_rebuilds_triggers_without_changing_inputs(indexed, tmp_path):
    args = amendment_files(tmp_path)
    baseline = replay.backtest_form4(**indexed, allow_index_times=True)
    before = radar._database().read_bytes()
    revised = replay.backtest_form4(**indexed, **args)
    assert [e["signal_day"] for e in baseline["events"]] == ["2024-01-04"]
    assert "amendment_review" not in baseline
    assert [e["signal_day"] for e in revised["events"]] == ["2024-01-06"]
    assert revised["events"][0]["score"] == 2
    assert revised["events"][0]["reported_value"] == "36"
    review = revised["amendment_review"]
    assert review["suspended_filings"] == review["indexed_amendments"] == 1
    assert review["suspensions"] == [{
        "accession": "0000000088-24-000001", "amendment": "0000000088-24-000091",
        "indexed_at": "2024-01-05T04:59:59+00:00",
    }]
    assert radar._database().read_bytes() == before
    assert replay.backtest_form4(**indexed, allow_index_times=True) == baseline


def test_later_index_never_rewrites_earlier_signal_and_can_reset_state(indexed, tmp_path):
    args = amendment_files(tmp_path, stamp="2024-01-05T05:00:00Z")
    result = replay.backtest_form4(**indexed, **args)
    assert [e["signal_day"] for e in result["events"]] == ["2024-01-04", "2024-01-06"]
    assert result["events"][0]["reported_value"] == "36"
    early = replay.backtest_form4(**{**indexed, "end": DAY}, **args)
    assert early["events"] == result["events"][:1]
    assert early["amendment_review"]["suspended_filings"] == 0


def test_amendment_can_break_warmup_but_cannot_create_a_buy(indexed, tmp_path):
    args = amendment_files(tmp_path, owner=2)
    data = {**indexed, "start": DAY + timedelta(days=1)}
    report = replay.backtest_form4(**data, **args)
    assert report["amendment_review"]["suspended_filings"] == 2
    assert [e["signal_day"] for e in report["events"]] == ["2024-01-06"]
    assert report["events"][0]["reported_value"] == "24"


@pytest.mark.parametrize("kw", [{"owner": 9}, {"original": "03-JAN-2024"}])
def test_different_owner_or_original_day_leaves_event_alone(indexed, tmp_path, kw):
    report = replay.backtest_form4(**indexed, **amendment_files(tmp_path, **kw))
    assert [e["signal_day"] for e in report["events"]] == ["2024-01-04"]
    assert report["amendment_review"]["suspended_filings"] == 0


@pytest.mark.parametrize("option,count", [
    ({"include_form": False}, "missing_quarter"),
    ({"include_index": False}, "missing_index"),
    ({"original": ""}, "missing_original_date"),
    ({"original": "11-JAN-2024"}, "invalid_original_date"),
    ({"original": "31-FEB-2024"}, "invalid_original_date"),
])
def test_missing_amendment_evidence_is_partial_not_backdated(indexed, tmp_path, option, count):
    report = replay.backtest_form4(**indexed, **amendment_files(tmp_path, **option))
    assert report["status"] == "partial"
    assert report["amendment_review"][count] == 1
    assert report["amendment_review"]["gap_examples"][count] == ["0000000088-24-000091"]
    assert report["amendment_review"]["suspended_filings"] == 0
    assert report["events"][0]["signal_day"] == str(DAY)


def test_unverified_original_day_is_not_inferred_from_visibility(data, tmp_path):
    report = replay.backtest_form4(**data, **amendment_files(tmp_path))
    assert report["status"] == "partial"
    assert report["amendment_review"]["undated_originals"] == 3
    assert report["amendment_review"]["suspended_filings"] == 0


@pytest.mark.parametrize("bad", ["no_index", "no_quarters", "no_opt_in", "conflict", "duplicate", "damaged"])
def test_invalid_amendment_review_rejected(indexed, tmp_path, bad):
    args = amendment_files(tmp_path, indexed_owner=9 if bad == "conflict" else 1)
    if bad == "no_index":
        args.pop("index_dir")
    if bad == "no_quarters":
        args.pop("amendment_quarters")
    if bad == "no_opt_in":
        args.pop("allow_index_times")
    if bad == "duplicate":
        args["amendment_quarters"] *= 2
    if bad == "damaged":
        args["amendment_quarters"][0].write_bytes(b"damaged")
    with pytest.raises(ValueError):
        replay.backtest_form4(**indexed, **args)


@pytest.mark.parametrize("complete", [True, False])
def test_amendment_cli_compact_report(indexed, tmp_path, monkeypatch, capfd, complete):
    from openinvest import cli
    args = amendment_files(tmp_path, include_form=complete)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "backtest-form4", "--start", str(DAY), "--end", str(indexed["end"]), "--as-of", str(LAST),
        "--prices", str(indexed["prices"]), "--all-caps", "--sessions", str(indexed["sessions"]),
        "--allow-index-times", "--index-dir", str(tmp_path), "--amendment-quarters", str(args["amendment_quarters"][0]),
    ])
    if complete:
        cli.main()
    else:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
    result = json.loads(capfd.readouterr().out)
    assert result["status"] == ("ok" if complete else "partial")
    assert "events" not in result and "suspensions" not in result["amendment_review"]
    assert "gap_examples" not in result["amendment_review"]
    assert result["amendment_review"]["suspended_filings"] == int(complete)


def test_duplicate_index_receipt_keeps_earliest_time_and_validates_owners(indexed, tmp_path):
    args = amendment_files(tmp_path)
    previous = tmp_path / "2024-01-04.idx.gz"
    raw = gzip.decompress(previous.read_bytes()).replace(b"Jan 4,", b"Jan 5,")
    later = tmp_path / "2024-01-05.idx.gz"

    def store(payload):
        later.write_bytes(gzip.compress(payload))
        later.with_suffix(".json").write_text(json.dumps({
            "date": "2024-01-05", "last_modified": "2024-01-06T04:00:00Z",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "url": "https://www.sec.gov/Archives/edgar/daily-index/2024/QTR1/master.20240105.idx",
        }))

    store(raw)
    result = replay.backtest_form4(**indexed, **args)
    assert result["amendment_review"]["indexed_amendments"] == 1
    assert result["events"][0]["signal_day"] == "2024-01-06"
    store(raw.replace(b"\n1|", b"\n9|").replace(b"data/1/", b"data/9/"))
    with pytest.raises(ValueError, match="冲突"):
        replay.backtest_form4(**indexed, **args)


def test_unrelated_quarter_receipt_cannot_change_a_prior_replay(indexed, tmp_path):
    args = amendment_files(tmp_path, stamp="2024-01-15T18:00:00Z")
    report = replay.backtest_form4(**indexed, **args)
    baseline = replay.backtest_form4(**indexed, allow_index_times=True)
    assert report["events"] == baseline["events"]
    assert report["horizons"] == baseline["horizons"]
    assert not report["amendment_review"]["suspensions"]


def titled_form(directory, seq, owner, title, *, compressed=False, **kwargs):
    from tests.test_discovery_radar import submission
    label = f"<securityTitle><value>{title}</value></securityTitle>" if title else ""
    raw = submission(seq, owner, day="20240104", accepted="20240104160501", date="2024-01-03", **kwargs)
    raw = raw.replace("<transactionDate>", label + "<transactionDate>").encode()
    file = directory / (paper(seq, owner)["accession"] + ".txt")
    if compressed:
        file = file.with_suffix(".txt.gz")
        raw = gzip.compress(raw)
    file.write_bytes(raw)
    return file


def test_common_stock_rebuilds_first_trigger_instead_of_filtering_events(data, tmp_path):
    # 首日买家一仅购买优先股；同一买家的两份普通股只算一票。第三位买家次日才披露。
    save(paper(4, 3, "2024-01-05T20:00:00Z"))
    titled_form(tmp_path, 1, 1, "Series A Preferred Stock")
    titled_form(tmp_path, 2, 2, "Common Stock", compressed=True)
    titled_form(tmp_path, 3, 2, "Class B Common Stock")
    titled_form(tmp_path, 4, 3, "Ordinary Shares")
    original = radar._database().read_bytes()
    baseline = replay.backtest_form4(**data)
    assert baseline["events"][0]["signal_day"] == "2024-01-04" and "common_stock_filter" not in baseline
    only = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    event, = only["events"]
    assert (event["signal_day"], event["score"], event["cap_status"]) == ("2024-01-05", 2, "below_min")
    assert len(event["evidence"]) == 3 and float(event["reported_value"]) == 630
    assert only["common_stock_filter"] == {"filings": 4, "transactions": 4, "included": 3,
                                           "not_matched": 1, "missing_title": 0}
    assert only["filing_clocks_including_warmup"] == baseline["filing_clocks_including_warmup"]
    assert radar._database().read_bytes() == original


@pytest.mark.parametrize("title", [
    "Common Stock", "Common", "  COMMON   SHARES ", "Class A Common Stock, par value $0.001 per share",
    "Class B Common", "Ordinary Shares", "Common Stock, $0.01 par value", "Common Stock, no par value",
    "Common Stock, Class C", "Common Stock (Class A)", "Class A Ordinary Share, par value US$0.0001",
    "Ordinary Shares, no par value per share", "Common stock , $0.001 par value",
    "Common Shares  ,  Class B", "Common Stock (Class A) , par value $0.01",
])
def test_common_stock_offline_titles(data, tmp_path, title):
    titled_form(tmp_path, 1, 1, title)
    titled_form(tmp_path, 2, 2, "common stock")
    titled_form(tmp_path, 3, 2, "Preferred Stock")
    result = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert result["selected"] == result["horizons"]["90d"]["n"] == 1
    assert result["common_stock_filter"]["included"] == 2
    assert float(result["events"][0]["reported_value"]) == 420


@pytest.mark.parametrize("title", [
    "", "Series B Preferred Shares", "Depositary Shares", "Common Units", "Restricted Common Stock Units",
    "Warrant to purchase Common Stock", "American Depositary Shares representing Ordinary Shares",
    "Series B convertible to Common Stock", "Common Stock Equivalent", "Common Stock / Preferred Stock",
    "Common Stock, shares subject to a prepaid forward", "Preferred Stock (Common Stock)",
    "Common Stock, Class C Preferred", "Class A Common Stock, Class B", "Common Stock (Class A",
    "Common Stock , , $0.001 par value", "Common Stock , Preferred Stock",
    "Common Stock, par value $1 par value", "Common Stock, $5", "Common Stock $0.00",
])
def test_common_stock_ambiguous_does_not_vote(data, tmp_path, title):
    titled_form(tmp_path, 1, 1, title)
    titled_form(tmp_path, 2, 2, "Common Stock")
    titled_form(tmp_path, 3, 2, "Common Stock")
    stats = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert stats["signals"] == 0 and stats["events"] == []
    review = stats["common_stock_filter"]
    assert review["missing_title"] == int(not title) and review["not_matched"] == int(bool(title))
    assert review["included"] == 2


@pytest.mark.parametrize("failure", ["missing", "duplicate", "changed", "other", "wrong_key", "xml_singletons"])
def test_common_stock_fails_closed_without_matching_originals(data, tmp_path, failure):
    original = radar._database().read_bytes()
    for seq, owner in [(1, 1), (2, 2), (3, 2)]:
        path = titled_form(tmp_path, seq, owner, "Common Stock")
    if failure == "missing":
        path.unlink()
    elif failure == "duplicate":
        path.with_suffix(".txt.gz").write_bytes(gzip.compress(path.read_bytes()))
    elif failure == "changed":
        titled_form(tmp_path, 3, 2, "Common Stock", price="1.00")
    elif failure == "other":
        titled_form(tmp_path, 3, 9, "Common Stock")
    elif failure == "xml_singletons":
        path.write_bytes(path.read_bytes().replace(
            b"</transactionCode>", b"</transactionCode><transactionCode>S</transactionCode>",
        ))
    else:
        path.write_bytes(titled_form(tmp_path, 4, 2, "Common Stock").read_bytes())
    reason = "XML.*重复" if failure == "xml_singletons" else "原件|编号|不符|冲突"
    with pytest.raises(ValueError, match=reason):
        replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert radar._database().read_bytes() == original


def test_common_stock_compares_declared_acceptance_with_original(data, tmp_path):
    save({**paper(3, 2), "accepted_at": "2024-01-04T21:05:00Z"})
    for seq, owner in [(1, 1), (2, 2), (3, 2)]:
        path = titled_form(tmp_path, seq, owner, "Common Stock")
    original = radar._database().read_bytes()
    with pytest.raises(ValueError, match="接收时刻"):
        replay.backtest_form4(**data, common_stock_originals=tmp_path)
    path.write_bytes(path.read_bytes().replace(b"20240104160501", b"20240104160500"))
    assert replay.backtest_form4(**data, common_stock_originals=tmp_path)["signals"] == 1
    assert radar._database().read_bytes() == original


def test_common_stock_cli_compact(data, tmp_path, monkeypatch, capfd):
    from openinvest import cli
    titled_form(tmp_path, 1, 1, "Depositary Shares")
    titled_form(tmp_path, 2, 2, "Common Stock")
    titled_form(tmp_path, 3, 2, "")
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "backtest-form4", "--start", str(DAY), "--end", str(DAY), "--as-of", str(LAST),
        "--prices", str(data["prices"]), "--caps", str(data["caps"]), "--sessions", str(data["sessions"]),
        "--common-stock-originals", str(tmp_path),
    ])
    cli.main()
    payload = json.loads(capfd.readouterr().out)
    assert payload["signals"] == 0 and "events" not in payload
    assert payload["common_stock_filter"]["missing_title"] == 1
    assert payload["original_checks"] == {"sha256_matched": 0, "fields_only": 3}



def test_common_stock_separates_trades_before_counting_buyers(data, tmp_path):
    # 同一份里先卖出、再买入优先股和普通股。只有最后一笔计入，编号应与入库时一致。
    for seq, owner in [(1, 1), (2, 2), (3, 2)]:
        titled_form(tmp_path, seq, owner, "Common Stock" if seq == 1 else "Depositary Shares")
    path = titled_form(tmp_path, 4, 3, "Common Stock")
    raw = path.read_text()
    left, right = "<nonDerivativeTransaction>", "</nonDerivativeTransaction>"
    purchase = raw[raw.index(left):raw.index(right) + len(right)]
    sale = purchase.replace(">P<", ">S<").replace(">A<", ">D<")
    preferred = purchase.replace("Common Stock", "Preferred Stock").replace(">20<", ">2<")
    path.write_text(raw.replace(purchase, sale + preferred + purchase))
    radar.import_edgar_form4(TIME, path=path)
    event, = replay.backtest_form4(**data)["events"]
    assert float(event["reported_value"]) == 861
    result = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    row, = result["events"]
    assert result["common_stock_filter"] == {
        "filings": 4, "transactions": 5, "included": 2, "not_matched": 3, "missing_title": 0,
    }
    assert row["score"] == 2 and len(row["evidence"]) == 2 and float(row["reported_value"]) == 420
    assert row["30d"]["excess_pp"] == pytest.approx(8)
    assert row["90d"]["excess_pp"] == pytest.approx(-30)


@pytest.mark.parametrize("substitute", [
    "<value>Common Stock</value><value>Preferred Stock</value>",
    "<value>Common Stock</value></securityTitle><securityTitle><value>Common Stock</value>",
    "<value>Common Stock<note/> Warrant</value>", "<value>  </value>",
    "<value>Common Stock</value> Equivalent", "Convertible into <value>Common Stock</value>",
    "<value>Common Stock</value><word> Warrant</word>",
])
def test_common_stock_incomplete_or_repeated_title(data, tmp_path, substitute):
    path = titled_form(tmp_path, 1, 1, "Common Stock")
    path.write_text(path.read_text().replace("<value>Common Stock</value>", substitute))
    titled_form(tmp_path, 2, 2, "Common Stock")
    titled_form(tmp_path, 3, 2, "Common Stock")
    result = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert result["signals"] == 0 and result["common_stock_filter"]["missing_title"] == 1


def test_common_stock_checks_warmup_but_not_future_filings(data, tmp_path):
    save(paper(4, 3, "2024-01-05T20:00:00Z"), paper(5, 4, "2024-01-11T20:00:00Z", "2024-01-10"))
    data["start"] = DAY + timedelta(days=1)
    for seq, owner in [(1, 1), (2, 2), (3, 2), (4, 3)]:
        titled_form(tmp_path, seq, owner, "Common Stock")
    warm = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert warm["events"] == [] and warm["common_stock_filter"]["filings"] == 4
    titled_form(tmp_path, 1, 1, "Depositary Shares")
    changed = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert [e["signal_day"] for e in changed["events"]] == ["2024-01-05"]


def test_common_stock_preserves_footnote_reference(data, tmp_path):
    path = titled_form(tmp_path, 1, 1, "Common Stock")
    path.write_text(path.read_text().replace("</securityTitle>", '<footnoteId id="F1"/></securityTitle>'))
    titled_form(tmp_path, 2, 2, "Common Stock")
    titled_form(tmp_path, 3, 2, "Common Stock")
    result = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert result["common_stock_filter"]["included"] == 3
    assert result["events"] == replay.backtest_form4(**data)["events"]


def test_common_stock_requires_directory(data, tmp_path):
    with pytest.raises(ValueError, match="原件目录"):
        replay.backtest_form4(**data, common_stock_originals=tmp_path / "missing")


def test_common_stock_respects_index_opt_in_and_amendments(indexed, tmp_path):
    from tests.test_discovery_radar import submission

    # 严格模式下，索引回执不会触发原件读取。
    strict = replay.backtest_form4(**indexed, common_stock_originals=tmp_path)
    assert strict["status"] == "no_eligible_timestamps" and strict["common_stock_filter"]["filings"] == 0
    for seq, owner in enumerate((1, 2, 2, 3), 1):
        day = "2024-01-06" if owner == 3 else "2024-01-04"
        stamp = day.replace("-", "")
        xml = submission(seq, owner, day=stamp, accepted=stamp + "161501", date=day, shares="2", price="6")
        title = "Preferred Stock" if seq == 2 else "Common Stock"
        xml = xml.replace("<transactionDate>", f"<securityTitle><value>{title}</value></securityTitle><transactionDate>")
        key = f"0000000088-24-{seq:06}"
        (tmp_path / (key + ".txt")).write_text(xml.replace(paper(seq, owner)["accession"], key))
    args = amendment_files(tmp_path)
    amended = replay.backtest_form4(**indexed, **args, common_stock_originals=tmp_path)
    event, = amended["events"]
    assert event["signal_day"] == "2024-01-06" and event["reported_value"] == "24"
    assert amended["amendment_review"]["suspended_filings"] == 1
    assert amended["common_stock_filter"]["included"] == 3


def test_original_digest_rejects_only_a_security_title_change(data, tmp_path):
    # 金额、日期、角色和编号完全相同。仅把第一位买家的优先股改为普通股就会凭空多出触发。
    first = titled_form(tmp_path, 1, 1, "Preferred Stock")
    radar.import_edgar_form4(TIME, path=first)
    titled_form(tmp_path, 2, 2, "Common Stock")
    titled_form(tmp_path, 3, 2, "Common Stock")
    before = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert before["signals"] == 0
    first.write_bytes(first.read_bytes().replace(b"Preferred Stock", b"Common Stock"))
    original = radar._database().read_bytes()
    with pytest.raises(ValueError, match="原件.*摘要"):
        replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert radar._database().read_bytes() == original


def test_original_digest_counts_only_pinned_uncompressed_content(data, tmp_path):
    for seq, owner in [(1, 1), (2, 2), (3, 2)]:
        file = titled_form(tmp_path, seq, owner, "Common Stock")
        if seq == 1:
            radar.import_edgar_form4(TIME, path=file)
            encoded = file.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8-sig")
            file.with_suffix(".txt.gz").write_bytes(gzip.compress(encoded))
            file.unlink()
    result = replay.backtest_form4(**data, common_stock_originals=tmp_path)
    assert result["signals"] == 1
    assert result["original_checks"] == {"sha256_matched": 1, "fields_only": 2}
    # 未提供原件的 JSONL 仍支持按字段核对。只读回放不得替它补写摘要。
    save(paper(1, 1))
    assert replay.backtest_form4(**data, common_stock_originals=tmp_path) == result
