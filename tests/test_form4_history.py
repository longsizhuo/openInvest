"""离线构造季度表与真实格式的日索引，防止将下载日、交易日或修订误作信号。"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta

import pytest
import requests

from openinvest.services import discovery_radar as radar
from openinvest.services.form4_backtest import signals
from openinvest.services.form4_history import backfill_form4, read_index
from tests.test_discovery_radar import submission, with_large_image

DAY = date(2024, 1, 4)
INDEXED = "2024-01-05T03:10:00Z"
PUBLIC = "2024-01-04T18:00:00Z"


def acc(n):
    return f"0000000088-24-{n:06}"


def test_discovery_modules_import_in_fresh_process(tmp_path):
    # 复用 CI 的完整测试步骤，避免模块间互相预加载掩盖循环依赖和导入时写库。
    code = """
import openinvest.services.discovery_radar
import openinvest.services.form4_scan
import openinvest.services.form4_market
import openinvest.services.form4_history
import openinvest.services.form4_backtest
import openinvest.calc.discovery_returns
"""
    env = dict(os.environ, INVEST_HOME=str(tmp_path), PYTHON_DOTENV_DISABLED="1")
    subprocess.run([sys.executable, "-B", "-c", code], env=env, check=True, timeout=30)
    assert not (tmp_path / "db" / "form4-radar.sqlite3").exists()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(radar, "INVEST_ROOT", tmp_path / "home")
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    monkeypatch.delenv("INVEST_API_BASE", raising=False)
    monkeypatch.setattr(requests.Session, "get", lambda *a, **k: pytest.fail("测试不应联网"))


@pytest.fixture
def source(tmp_path):
    q = tmp_path / "2024q1.zip"
    with zipfile.ZipFile(q, "w") as z:
        table = "ACCESSION_NUMBER\tFILING_DATE\tDOCUMENT_TYPE\tISSUERCIK\tISSUERTRADINGSYMBOL\n"
        owners = "ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNER_RELATIONSHIP\n"
        trades = ("ACCESSION_NUMBER\tTRANS_DATE\tTRANS_CODE\tEQUITY_SWAP_INVOLVED\tTRANS_ACQUIRED_DISP_CD"
                  "\tTRANS_PRICEPERSHARE\tTRANS_SHARES\n")
        for i in range(1, 12):
            kind = "4/A" if i == 3 else "4"
            role = "Director,Officer" if i == 2 else "TenPercentOwner" if i == 4 else "Officer"
            table += f"{acc(i)}\t04-JAN-2024\t{kind}\t88\tDEMO\n"
            owners += f"{acc(i)}\t{i}\t{role}\n"
            stamp = "05-JAN-2024" if i == 6 else "03-JAN-2024"
            code = "M" if i == 7 else "P"
            price = 0 if i == 8 else 10
            direction = "D" if i == 9 else "A"
            swap = "1" if i == 10 else "" if i == 11 else "false"
            trades += f"{acc(i)}\t{stamp}\t{code}\t{swap}\t{direction}\t{price}\t20\n"
        z.writestr("SUBMISSION.tsv", table)
        z.writestr("REPORTINGOWNER.tsv", owners + f"{acc(5)}\t22\tDirector\n")
        z.writestr("NONDERIV_TRANS.tsv", trades + f"{acc(2)}\t04-JAN-2024\tP\t0\tA\t5.5\t1\n")
    raw = ("Description: Daily Index of EDGAR Dissemination Feed\nLast Data Received: Jan 4, 2024\n"
           "CIK|Company Name|Form Type|Date Filed|File Name\n")
    for i in (1, 2):
        for cik in (88, i):
            raw += f"{cik}|Company|4|20240104|edgar/data/{cik}/{acc(i)}.txt\n"
    path = tmp_path / "2024-01-04.idx.gz"
    path.write_bytes(gzip.compress(raw.encode()))
    path.with_suffix(".json").write_text(json.dumps({
        "date": "2024-01-04", "last_modified": INDEXED,
        "sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "url": "https://www.sec.gov/Archives/edgar/daily-index/2024/QTR1/master.20240104.idx",
    }))
    return q


def test_quarter_mixed_valid_and_future_purchase_never_emits_partial_filing(source, tmp_path):
    from collections import Counter
    from openinvest.services.form4_history import _quarter

    changed = tmp_path / "mixed.zip"
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(changed, "w") as new:
        for name in old.namelist():
            value = old.read(name)
            if name == "NONDERIV_TRANS.tsv":
                value += f"{acc(1)}\t05-JAN-2024\tP\t0\tA\t10\t20\n".encode()
            new.writestr(name, value)
    with zipfile.ZipFile(changed) as z:
        stats = Counter()
        filtered = _quarter(z, DAY, DAY, stats)
        assert acc(1) not in filtered and acc(2) in filtered
        assert stats["future_trade_filings_excluded"] == 2
    with zipfile.ZipFile(changed) as z:
        planned = _quarter(z, DAY, DAY, Counter(), with_originals=True)
        assert acc(1) in planned  # original can independently adjudicate the quarter discrepancy


def clocks(tmp_path, *pairs):
    path = tmp_path / "times.jsonl"
    path.write_text("".join(json.dumps({"accession": acc(n), "filed_at": t}) + "\n" for n, t in pairs))
    return path


@pytest.mark.parametrize("extra", ['"filed_at":"2024-01-06T00:00:00Z"', '"accession":"bad"'])
def test_unique_json_quarter_clocks_checked_before_import(tmp_path, source, extra):
    path = clocks(tmp_path, (1, PUBLIC), (2, PUBLIC))
    first, second = path.read_text(encoding="utf-8").splitlines()
    path.write_text(first + "\n{" + extra + "," + second[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path, filed_times=path)
    assert not radar._database().exists()


def test_indexed_backfill_is_idempotent_and_requires_opt_in(tmp_path, source):
    report = backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    assert report["status"] == "ok"
    assert report["counts"]["original_filings"] == 10
    assert report["counts"]["amendments_excluded"] == 1
    assert report["counts"]["invalid_amount_rows"] == report["counts"]["invalid_trade_date_rows"] == 1
    assert report["counts"]["indexed"] == report["inserted_filings"] == 2
    assert backfill_form4([source], DAY, DAY, index_dir=tmp_path)["duplicate_filings"] == 2
    assert radar.get_discovery_radar(as_of="2024-01-05T03:09:59Z")["candidates"] == []
    row, = radar.get_discovery_radar(as_of=INDEXED)["candidates"]
    assert row["reported_value"] == "405.5" and row["score"] == 2
    assert all("indexed_at" in e and "filed_at" not in e for e in row["evidence"])
    assert not signals(DAY, DAY)[0]
    assert signals(DAY, DAY, allow_index_times=True)[0][0]["score"] == 2
    assert not signals(DAY + timedelta(days=1), DAY + timedelta(days=2), allow_index_times=True)[0]


def test_verified_times_missing_and_conflict(tmp_path, source):
    report = backfill_form4([source], DAY, DAY, filed_times=clocks(tmp_path, (2, PUBLIC)))
    assert report["status"] == "partial" and report["missing_time"] == 1
    assert report["eligible_filings"] == 1 and report["purchase_candidates"] == 2
    # 第二条时间冲突时，第一条即使已写入也须回滚。
    with pytest.raises(ValueError, match="冲突"):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    assert not signals(DAY, DAY, allow_index_times=True)[0]
    times = clocks(tmp_path, (1, PUBLIC), (2, PUBLIC))
    backfill_form4([source], DAY, DAY, filed_times=times, index_dir=tmp_path)
    assert signals(DAY, DAY)[0][0]["score"] == 2


@pytest.mark.parametrize("stamp", ["2024-01-03T22:00:00Z", "2024-01-04", "2024-01-06T00:00:00Z"])
def test_bad_clocks_do_not_write(tmp_path, source, stamp):
    with pytest.raises(ValueError):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path, filed_times=clocks(tmp_path, (1, stamp)))
    assert not radar._database().exists()


@pytest.mark.parametrize("field", ["url", "date", "last_modified", "sha256", "listing_time"])
def test_invalid_master_receipt(tmp_path, source, field):
    path = tmp_path / "2024-01-04.idx.json"
    data = json.loads(path.read_text())
    data[field] = "invalid"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    assert not radar._database().exists()


@pytest.mark.parametrize(("day", "stamp", "listed", "zone"), [
    ("2026-09-30", "2026-10-01T02:02:24Z", "10/01/2026 02:02:24 AM", None),
    ("2026-10-30", "2026-10-31T02:01:48Z", "10/30/2026 10:01:48 PM", "America/New_York"),
    ("2026-11-02", "2026-11-03T03:01:41Z", "11/02/2026 10:01:41 PM", "America/New_York"),
])
def test_listing_timezone_checks_http_instant_without_shifting_it(tmp_path, day, stamp, listed, zone):
    # SEC 不同季度的目录时间可能按 UTC 或美东显示，回放始终用 HTTP 的带时区时刻。
    path = tmp_path / f"{day}.idx.gz"
    raw = b"Daily Index of EDGAR Dissemination Feed"
    path.write_bytes(gzip.compress(raw))
    quarter = (date.fromisoformat(day).month - 1) // 3 + 1
    data = {
        "date": day, "last_modified": stamp, "listing_time": listed,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "url": f"https://www.sec.gov/Archives/edgar/daily-index/2026/QTR{quarter}/master.{day.replace('-', '')}.idx",
    }
    if zone:
        data["listing_timezone"] = zone
    path.with_suffix(".json").write_text(json.dumps(data))
    assert read_index(path) == (date.fromisoformat(day), datetime.fromisoformat(stamp), raw)


@pytest.mark.parametrize(("listed", "zone"), [
    ("01/04/2024 10:10:00 PM", None),  # 不根据差值自动猜测时区。
    ("01/04/2024 10:10:01 PM", "America/New_York"),
    ("01/04/2024 11:10:00 PM", "America/New_York"),  # 冬季不能使用夏令时偏移。
    ("01/05/2024 03:10:00 AM", "Asia/Shanghai"),
    (None, "America/New_York"),
])
def test_listing_metadata_mismatch_does_not_write(tmp_path, source, listed, zone):
    path = tmp_path / "2024-01-04.idx.json"
    data = json.loads(path.read_text())
    if listed:
        data["listing_time"] = listed
    if zone:
        data["listing_timezone"] = zone
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    assert not radar._database().exists()


def test_missing_source_and_duplicate_quarters(tmp_path, source):
    with pytest.raises(ValueError):
        backfill_form4([source], DAY, DAY)
    with pytest.raises(ValueError):
        backfill_form4([source] * 2, DAY, DAY, index_dir=tmp_path)
    with pytest.raises(ValueError):
        backfill_form4([source], DAY, DAY, filed_times=clocks(tmp_path, (1, PUBLIC), (1, PUBLIC)))
    assert not radar._database().exists()


def test_verified_clock_preceding_acceptance(tmp_path, source):
    proof = tmp_path / "clocks.jsonl"
    proof.write_text(json.dumps({"accession": acc(1), "filed_at": PUBLIC, "accepted_at": INDEXED}))
    with pytest.raises(ValueError, match="接收时刻"):
        backfill_form4([source], DAY, DAY, filed_times=proof)
    assert not radar._database().exists()


@pytest.mark.parametrize("column,wrong", [
    ("visible_at", "2000-01-01"), ("issuer", "0000000042"), ("outcome", "excluded"),
])
def test_inconsistent_receipt_never_becomes_verified(tmp_path, source, column, wrong):
    backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    with closing(sqlite3.connect(radar._database())) as db, db:
        db.execute(f"UPDATE form4_scans SET {column}=?", (wrong,))
    with pytest.raises(ValueError, match="回执"):
        signals(DAY, DAY)


@pytest.mark.parametrize("missing", ["row", "table"])
def test_missing_receipt_cannot_promote_index_times(tmp_path, source, missing):
    backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    # 旧研究库或损坏的回执都不能把索引证据变成已核实的首发时间。
    with closing(sqlite3.connect(radar._database())) as db, db:
        db.execute("DELETE FROM form4_scans" if missing == "row" else "DROP TABLE form4_scans")
    assert signals(DAY, DAY) == ([], {"unverified": 2})
    assert signals(DAY, DAY, allow_index_times=True) == ([], {"unverified": 2})
    row, = radar.get_discovery_radar(as_of=INDEXED)["candidates"]
    assert all("unverified_at" in t for t in row["evidence"])
    assert backfill_form4([source], DAY, DAY, index_dir=tmp_path)["duplicate_filings"] == 2
    assert not signals(DAY, DAY)[0]
    assert signals(DAY, DAY, allow_index_times=True)[0]


def test_backfill_cli_partial(tmp_path, source, monkeypatch, capfd):
    from openinvest import cli
    times = clocks(tmp_path, (1, PUBLIC))
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "backfill-form4", str(source), "--start", str(DAY), "--end", str(DAY), "--filed-times", str(times),
    ])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert json.loads(capfd.readouterr().out)["missing_examples"] == [acc(2)]


def original(n, **fields):
    data = submission(n, n, accepted="20240104124500", day="20240104", date=fields.pop("date", "2024-01-03"), **fields)
    return data.replace(f"0000000088-26-{n:06}", acc(n)).encode()


@pytest.mark.parametrize("accepted", ["2024-01-04T17:45:01Z", "2024-01-04T12:44:59-05:00"])
@pytest.mark.parametrize("number", [1, 6])
def test_original_declared_acceptance_must_equal_header(tmp_path, source, accepted, number):
    path = tmp_path / "proof.jsonl"
    row = {"accession": acc(number), "filed_at": PUBLIC, "accepted_at": accepted}
    path.write_text(json.dumps(row))
    date_str = "2024-01-05" if number == 6 else "2024-01-03"
    (tmp_path / (acc(number) + ".txt")).write_bytes(original(number, date=date_str))
    with pytest.raises(ValueError, match="接收时刻"):
        backfill_form4([source], DAY, DAY, filed_times=path, filings_dir=tmp_path)
    assert not radar._database().exists()
    path.write_text(json.dumps({**row, "accepted_at": "2024-01-04T12:45:00-05:00"}))
    result = backfill_form4([source], DAY, DAY, filed_times=path, filings_dir=tmp_path)
    assert result["eligible_filings"] == int(number == 1)
    assert result["excluded_future_filings"] == int(number == 6)


def test_quarter_declared_acceptance_checks_last_trade_in_eastern_time(tmp_path, source):
    path = tmp_path / "proof.jsonl"
    # 第二份申报有两笔买入，只有第二笔晚于接收时的美东日期。
    row = {"accession": acc(2), "filed_at": PUBLIC, "accepted_at": "2024-01-04T04:59:59Z"}
    path.write_text(json.dumps(row))
    with pytest.raises(ValueError, match="接收"):
        backfill_form4([source], DAY, DAY, filed_times=path)
    assert not radar._database().exists()
    path.write_text(json.dumps({**row, "accepted_at": "2024-01-04T05:00:00Z"}))
    assert backfill_form4([source], DAY, DAY, filed_times=path)["eligible_filings"] == 1


def test_original_plan_cli_does_not_import(tmp_path, source, monkeypatch, capfd):
    from openinvest import cli
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", [
        "openinvest", "backfill-form4", str(source), "--start", str(DAY), "--end", str(DAY), "--plan-originals",
    ])
    cli.main()
    report = json.loads(capfd.readouterr().out)
    assert report["needed"] == report["purchase_candidates"] == 4
    assert [v["accession"] for v in report["filings"]] == [acc(i) for i in (1, 2, 6, 8)]
    assert report["filings"][0]["url"] == f"https://www.sec.gov/Archives/edgar/data/88/000000008824000001/{acc(1)}.txt"
    (tmp_path / (acc(1) + ".txt.gz")).write_bytes(gzip.compress(original(1)))
    (tmp_path / (acc(6) + ".txt")).write_bytes(original(6))
    rest = backfill_form4([source], DAY, DAY, filings_dir=tmp_path, plan_originals=True)
    assert rest["present"] == rest["needed"] == 2
    assert [v["accession"] for v in rest["filings"]] == [acc(2), acc(8)]
    with pytest.raises(ValueError, match="清单模式"):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path, plan_originals=True)
    assert not radar._database().exists()


def test_raw_rechecks_zero_and_uses_unrounded_amount(tmp_path, source):
    times = clocks(tmp_path, *((n, PUBLIC) for n in (1, 2, 6, 8)))
    (tmp_path / (acc(1) + ".txt")).write_bytes(original(1, price=".4254", shares="50000"))
    (tmp_path / (acc(2) + ".txt.gz")).write_bytes(gzip.compress(original(2, price="0")))
    (tmp_path / (acc(6) + ".txt")).write_bytes(original(6, date="2024-01-05"))
    (tmp_path / (acc(8) + ".txt.gz")).write_bytes(gzip.compress(original(8, price=".002", shares="250000")))
    opts = {"filed_times": times, "filings_dir": tmp_path}
    report = backfill_form4([source], DAY, DAY, **opts)
    assert report["status"] == "ok" and report["purchase_candidates"] == 4
    assert report["inserted_filings"] == report["eligible_filings"] == 2
    assert report["counts"]["recovered_from_originals"] == report["counts"]["no_original_purchase"] == 1
    assert report["skipped_filings"] == 2
    assert report["excluded_future_examples"] == [acc(6)]
    assert backfill_form4([source], DAY, DAY, **opts)["duplicate_filings"] == 2
    row, = signals(DAY, DAY)[0]
    assert row["reported_value"] == "21770.0000"
    assert [t["filed_at"] for t in row["evidence"]] == ["2024-01-04T18:00:00.000000+00:00"] * 2
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT DISTINCT accepted_at FROM form4_scans").fetchall() == [("2024-01-04T17:45:00+00:00",)]


def test_large_graphic_in_compressed_backfill(tmp_path, source):
    path = tmp_path / (acc(1) + ".txt.gz")
    path.write_bytes(gzip.compress(with_large_image(original(1))))
    report = backfill_form4([source], DAY, DAY, index_dir=tmp_path, filings_dir=tmp_path)
    assert report["inserted_filings"] == 1 and report["missing_original_examples"] == [acc(2)]
    path.write_bytes(gzip.compress(with_large_image(original(1), 4 * 1024**2)))
    with pytest.raises(ValueError, match="4 MiB"):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path, filings_dir=tmp_path)


def test_xml_singletons_reject_ambiguous_original_during_quarter_backfill(tmp_path, source):
    times = clocks(tmp_path, (1, PUBLIC), (2, PUBLIC))
    (tmp_path / (acc(1) + ".txt")).write_bytes(original(1))
    (tmp_path / (acc(2) + ".txt")).write_bytes(original(2).replace(
        b"</transactionCode>", b"</transactionCode><transactionCode>S</transactionCode>",
    ))
    with pytest.raises(ValueError, match="原件校验失败"):
        backfill_form4([source], DAY, DAY, filed_times=times, filings_dir=tmp_path)
    assert not radar._database().exists()


def test_missing_original_never_falls_back_to_quarter(tmp_path, source):
    (tmp_path / (acc(1) + ".txt")).write_bytes(original(1))
    report = backfill_form4([source], DAY, DAY, index_dir=tmp_path, filings_dir=tmp_path)
    assert report["status"] == "partial" and report["missing_original_examples"] == [acc(2)]
    assert report["missing_time"] == 2 and report["inserted_filings"] == 1
    assert not signals(DAY, DAY, allow_index_times=True)[0]


@pytest.mark.parametrize("changed", [{"price": "0"}, {"date": "2024-01-05"}])
def test_excluded_original_cannot_be_replaced_by_quarter(tmp_path, source, changed):
    # 先读原件，后读金额非零的季表。后者不能补入已排除的编号，整批须回滚。
    path = tmp_path / (acc(2) + ".txt")
    path.write_bytes(original(2, **changed))
    result = backfill_form4([source], DAY, DAY, index_dir=tmp_path, filings_dir=tmp_path)
    assert result["eligible_filings"] == 0 and result["missing_originals"] == 1
    with pytest.raises(ValueError, match="已有回执"):
        backfill_form4([source], DAY, DAY, index_dir=tmp_path)
    with closing(sqlite3.connect(radar._database())) as db:
        assert not db.execute("SELECT 1 FROM discovery_candidates").fetchone()
        assert db.execute("SELECT accession,outcome FROM form4_scans").fetchall() == [(acc(2), "excluded")]


def test_original_does_not_silently_leave_quarter_purchase_in_place(tmp_path, source):
    opts = {"filed_times": clocks(tmp_path, (1, PUBLIC))}
    backfill_form4([source], DAY, DAY, **opts)
    (tmp_path / (acc(1) + ".txt")).write_bytes(original(1, price="0"))
    with pytest.raises(ValueError, match="冲突"):
        backfill_form4([source], DAY, DAY, filings_dir=tmp_path, **opts)
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT outcome FROM form4_scans").fetchall() == [("eligible",)]


def test_same_timestamp_does_not_upgrade_indexed_receipt(tmp_path, source):
    # 单份导入声明首次公开时间，即使时间值恰好相同也不能覆盖原有索引依据。
    path = tmp_path / (acc(1) + ".txt")
    path.write_bytes(original(1))
    backfill_form4([source], DAY, DAY, filings_dir=tmp_path, index_dir=tmp_path)
    with pytest.raises(ValueError, match="回执"):
        radar.import_edgar_form4(INDEXED, path=path)
    assert signals(DAY, DAY) == ([], {"indexed": 1})


@pytest.mark.parametrize("mode", ["wrong_number", "wrong_symbol", "broken_gzip", "two_files", "before_accepted"])
def test_bad_original_aborts_the_whole_batch(tmp_path, source, mode):
    (tmp_path / (acc(1) + ".txt")).write_bytes(original(1))
    path = tmp_path / (acc(2) + ".txt")
    if mode == "wrong_number":
        path.write_bytes(original(1))
    elif mode == "wrong_symbol":
        path.write_bytes(original(2, symbol="OTHER"))
    elif mode == "broken_gzip":
        path.with_suffix(".txt.gz").write_bytes(gzip.compress(original(2))[:-1])
    else:
        path.write_bytes(original(2))
        if mode == "two_files":
            path.with_suffix(".txt.gz").write_bytes(gzip.compress(original(2)))
    stamp = "2024-01-04T17:44:59Z" if mode == "before_accepted" else PUBLIC
    with pytest.raises(ValueError, match="原件校验失败"):
        backfill_form4([source], DAY, DAY, filed_times=clocks(tmp_path, (1, PUBLIC), (2, stamp)), filings_dir=tmp_path)
    assert not radar._database().exists()


@pytest.mark.parametrize("traded", ["2024-01-03", "2024-01-05"])
def test_original_digest_quarter_change_rolls_back_the_batch(source, tmp_path, traded):
    first, second = (tmp_path / (acc(i) + ".txt") for i in (1, 2))
    first.write_bytes(original(1))
    stable = original(2, date=traded)
    second.write_bytes(stable)
    backfill_form4([source], DAY, DAY, filed_times=clocks(tmp_path, (2, PUBLIC)), filings_dir=tmp_path)
    second.write_bytes(stable.replace(b"form4.xml", b"new.xml"))
    proof = clocks(tmp_path, (1, PUBLIC), (2, PUBLIC))
    with pytest.raises(ValueError, match="原件.*摘要"):
        backfill_form4([source], DAY, DAY, filed_times=proof, filings_dir=tmp_path)
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT accession FROM form4_scans").fetchall() == [(acc(2),)]
        assert db.execute("SELECT accession,sha256 FROM form4_originals").fetchall() == [
            (acc(2), hashlib.sha256(stable).hexdigest()),
        ]
    second.write_bytes(stable)
    assert backfill_form4([source], DAY, DAY, filed_times=proof, filings_dir=tmp_path)["inserted_filings"] == 1
