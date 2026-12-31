"""仅使用合成申报和复权价，测试跨日窗口、收益端点与缺报处理。"""
from __future__ import annotations

import json
import sys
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
        rows = radar._parse(record)
        radar._store([(record["accession"], rows)], receipt=(
            record["accession"], DAY.isoformat(), rows[0][4], rows[0][2], "observed", "", "eligible",
        ))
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
