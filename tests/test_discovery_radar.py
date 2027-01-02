"""合成申报验证，不连接 SEC 或任何用户账本。"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing

import pytest
import requests

from openinvest.services import discovery_radar as radar

STAMP = "2026-12-30T21:00:00Z"


def filing(seq=1, owner=1, *, symbol="DEMO", issuer=88, filed_at=STAMP, date="2026-12-28",
           role="isOfficer", code="P", side="A", shares="20", price="10.50", swap="0"):
    return {
        "accession": f"0000000088-26-{seq:06d}",
        "filed_at": filed_at,
        "xml": f"""<ownershipDocument><documentType>4</documentType>
          <issuer><issuerCik>{issuer}</issuerCik><issuerTradingSymbol>{symbol}</issuerTradingSymbol></issuer>
          <reportingOwner>
            <reportingOwnerId><rptOwnerCik>{owner}</rptOwnerCik></reportingOwnerId>
            <reportingOwnerRelationship><{role}>true</{role}></reportingOwnerRelationship>
          </reportingOwner>
          <nonDerivativeTable><nonDerivativeTransaction>
            <transactionDate><value>{date}</value></transactionDate>
            <transactionCoding><transactionCode>{code}</transactionCode>
              <equitySwapInvolved>{swap}</equitySwapInvolved></transactionCoding>
            <transactionAmounts>
              <transactionShares><value>{shares}</value></transactionShares>
              <transactionPricePerShare><value>{price}</value></transactionPricePerShare>
              <transactionAcquiredDisposedCode><value>{side}</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
          </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>""",
    }


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(radar, "INVEST_ROOT", tmp_path)
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    monkeypatch.delenv("INVEST_API_BASE", raising=False)


def load(*records):
    path = radar.INVEST_ROOT / "fixtures.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return radar.import_form4(path)


@pytest.mark.parametrize("received", [
    "2026-12-30T21:00:00.000001Z", "2026-12-28T01:00:00Z", "2026-12-30", None,
])
def test_json_declared_acceptance_rejects_bad_order_and_rolls_back(received):
    # 第二项的 UTC 日期看似与交易同日，但接收时美东仍是前一天。
    with pytest.raises(ValueError, match="第 2 行"):
        load(filing(), {**filing(2, 2), "accepted_at": received})
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT COUNT(*) FROM form4_scans").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM discovery_candidates").fetchone() == (0,)


@pytest.mark.parametrize("extra", [
    '"filed_at":"2026-12-31T22:00:00Z"', r'"filed\u005fat":"2026-12-29T21:00:00Z"',
    '"accepted_at":"2026-12-31T22:00:00Z"', '"xml":"invalid"', '"accession":"bad"',
])
def test_unique_json_filing_fields_are_required_for_verified_time(extra):
    # 普通 JSON 解码只留下末值，既可能把披露日提前，也可能抹掉与原件冲突的接收时间。
    record = {**filing(2, 2), "accepted_at": STAMP}
    path = radar.INVEST_ROOT / "records.jsonl"
    path.write_text(json.dumps(filing()) + "\n{" + extra + "," + json.dumps(record)[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 行"):
        radar.import_form4(path)
    with closing(sqlite3.connect(radar._database())) as db:
        for table in ("form4_scans", "discovery_candidates"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


def test_unique_json_allows_same_key_in_separate_objects():
    info = {"source": "audit", "note": {"source": "nested"}}
    assert load({**filing(), **info}, {**filing(2, 2), **info})["inserted_filings"] == 2


def test_json_declared_acceptance_is_not_an_original_header():
    source = {**filing(), "accepted_at": "2026-12-30T16:00:00-05:00"}
    assert load(source)["inserted_filings"] == 1
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT basis, accepted_at FROM form4_scans").fetchone() == ("verified", "")


@pytest.mark.parametrize("order", ["json_first", "raw_first", "replay"])
@pytest.mark.parametrize("code", ["P", "M"])
def test_declared_acceptance_survives_replay_without_replacing_header(tmp_path, order, code):
    path = tmp_path / "source.txt"
    path.write_text(submission(code=code))
    same = {**filing(code=code), "accepted_at": STAMP}
    other = {**same, "accepted_at": "2026-12-30T20:59:59Z"}
    if order == "raw_first":
        radar.import_edgar_form4(STAMP, path=path)
        with pytest.raises(ValueError, match="接收时刻"):
            load(other)
        load(same)
    else:
        load(other)
        load(filing(code=code))
        with pytest.raises(ValueError, match="接收时刻"):
            if order == "replay":
                load(same)
            else:
                radar.import_edgar_form4(STAMP, path=path)
        path.write_text(submission(code=code, accepted="20261230155959"))
        radar.import_edgar_form4(STAMP, path=path)
    expectation = "2026-12-30T21:00:00+00:00" if order == "raw_first" else "2026-12-30T20:59:59+00:00"
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT accepted_at FROM form4_scans").fetchall() == [(expectation,)]


def test_conflicting_declared_acceptance_rolls_back_whole_batch():
    row = {**filing(), "accepted_at": STAMP}
    with pytest.raises(ValueError, match="接收时刻"):
        load(row, {**row, "accepted_at": "2026-12-30T20:59:59Z"})
    # 失败批次不能留下待核实时间。改用另一时间可以正常导入。
    assert load({**row, "accepted_at": "2026-12-30T20:00:00Z"})["inserted_filings"] == 1


def test_cutoff_and_duplicate_replay():
    assert radar.get_discovery_radar(as_of=STAMP)["status"] == "no_data"
    assert not radar._database().exists()
    first = filing(filed_at="2026-12-29T14:00:00-05:00")
    second = filing(2, 2, role="isDirector", price="0.25")
    result = load(first, second, second, filing(3, 1))
    assert (result["inserted_filings"], result["duplicate_filings"]) == (3, 1)
    assert load(second)["duplicate_filings"] == 1
    assert radar.get_discovery_radar(as_of="2026-12-30T20:59:59.999999Z")["candidates"] == []
    row, = radar.get_discovery_radar(as_of="2026-12-31T05:00:00+08:00")["candidates"]
    assert row["symbol"] == "DEMO" and row["score"] == 2
    assert row["reported_value"] == "425.00"
    assert len(row["evidence"]) == 3
    assert row["evidence"][0]["url"].endswith("/000000008826000001/0000000088-26-000001-index.html")
    assert radar.get_discovery_radar(min_score=3, as_of=STAMP)["candidates"] == []
    assert radar.get_discovery_radar(window_days=2, as_of=STAMP)["candidates"] == []


@pytest.mark.parametrize("fields", [
    {"code": "M"}, {"code": "A"}, {"side": "D"}, {"swap": "1"}, {"role": "isTenPercentOwner"},
    {"price": "NaN"}, {"price": "0"}, {"shares": "-1"}, {"shares": "1e90"},
    {"price": "."}, {"price": ".0"}, {"price": "..2"}, {"shares": ".123456789"},
])
def test_excluded_transactions(fields):
    assert load(filing(**fields))["skipped_filings"] == 1


@pytest.mark.parametrize(("flag", "included"), [
    ("", False), ("<equitySwapInvolved/>", False), ("<equitySwapInvolved>true</equitySwapInvolved>", False),
    ("<equitySwapInvolved>false</equitySwapInvolved>", True), ("<equitySwapInvolved>0</equitySwapInvolved>", True),
])
def test_xml_swap_must_be_explicit_for_json_and_native(tmp_path, flag, included):
    # 同一份申报先用 JSONL 再用原件核对，缺失标志不能让第二名买家入选。
    previous = "<equitySwapInvolved>0</equitySwapInvolved>"
    other = filing(2, 2)
    other["xml"] = other["xml"].replace(previous, flag)
    assert load(filing(), other)["inserted_filings"] == 1 + int(included)
    path = tmp_path / "other.txt"
    path.write_text(submission(2, 2).replace(previous, flag), encoding="utf-8")
    result = radar.import_edgar_form4(STAMP, path=path)
    assert result["duplicate_filings" if included else "skipped_filings"] == 1
    assert len(radar.get_discovery_radar(as_of=STAMP)["candidates"]) == int(included)


def test_xml_swap_is_checked_per_transaction():
    # 没写是否涉及互换的行不能借用另一行的标志，同一申报中明确合格的买入仍然有效。
    row = filing()
    start, end = "<nonDerivativeTransaction>", "</nonDerivativeTransaction>"
    tx = start + row["xml"].split(start)[1].split(end)[0] + end
    unknown = tx.replace("<equitySwapInvolved>0</equitySwapInvolved>", "")
    row["xml"] = row["xml"].replace(tx, unknown + tx)
    load(row, filing(2, 2))
    event, = radar.get_discovery_radar(as_of=STAMP)["candidates"]
    assert event["score"] == 2 and event["reported_value"] == "420.00"


def test_omitted_leading_zero_preserves_original_precision():
    load(filing(shares="50000", price=".4254"), filing(2, 2, shares=".5", price="3.03"))
    row, = radar.get_discovery_radar(as_of=STAMP)["candidates"]
    assert row["reported_value"] == "21271.5150"


def test_conflicting_replay_rolls_back():
    load(filing())
    with pytest.raises(ValueError, match="冲突"):
        load(filing(2, 2), filing(price="15.1"))
    assert radar.get_discovery_radar(as_of=STAMP)["candidates"] == []


@pytest.mark.parametrize("first", ["jsonl", "edgar"])
def test_excluded_import_cannot_become_purchase(tmp_path, first):
    source = tmp_path / "filing.txt"
    if first == "edgar":
        source.write_text(submission(code="M"), encoding="utf-8")
        assert radar.import_edgar_form4(STAMP, path=source)["skipped_filings"] == 1
    else:
        assert load(filing(code="M"))["skipped_filings"] == 1
    with pytest.raises(ValueError, match="已有回执"):
        load(filing(2, 2), filing())
    assert not radar.get_discovery_radar(as_of=STAMP)["candidates"]
    source.write_text(submission(), encoding="utf-8")
    with pytest.raises(ValueError, match="已有回执"):
        radar.import_edgar_form4(STAMP, path=source)


def test_mixed_outcomes_in_one_file_roll_back():
    with pytest.raises(ValueError, match="已有回执"):
        load(filing(code="M"), filing())
    assert load(filing())["inserted_filings"] == 1


@pytest.mark.parametrize(("before", "after"), [
    ("</documentType>", "</documentType><documentType>4/A</documentType>"),
    ("</issuerCik>", "</issuerCik><issuerCik>44</issuerCik>"),
    ("</issuerTradingSymbol>", "</issuerTradingSymbol><issuerTradingSymbol>XYZ</issuerTradingSymbol>"),
    ("</rptOwnerCik>", "</rptOwnerCik><rptOwnerCik>1</rptOwnerCik>"),
    ("</reportingOwnerId>", "</reportingOwnerId><reportingOwnerId/>"),
    ("</isOfficer>", "</isOfficer><isOfficer>false</isOfficer>"),
    ("</isOfficer>", "</isOfficer><isDirector>1</isDirector><isOfficer>1</isOfficer>"),
    ("</reportingOwnerRelationship>", "</reportingOwnerRelationship><reportingOwnerRelationship/>"),
    ("</nonDerivativeTable>", "</nonDerivativeTable><nonDerivativeTable/>"),
    ("</transactionCoding>", "</transactionCoding><transactionCoding/>"),
    ("</transactionCode>", "</transactionCode><transactionCode>S</transactionCode>"),
    ("</equitySwapInvolved>", "</equitySwapInvolved><equitySwapInvolved>1</equitySwapInvolved>"),
    ("</transactionAmounts>", "</transactionAmounts><transactionAmounts/>"),
    ("</transactionAcquiredDisposedCode>", "</transactionAcquiredDisposedCode><transactionAcquiredDisposedCode/>"),
    ("</transactionDate>", "</transactionDate><transactionDate><value>2026-12-31</value></transactionDate>"),
    ("<value>20</value>", "<value>20</value><value>0</value>"),
    ("</transactionPricePerShare>", "</transactionPricePerShare><transactionPricePerShare/>"),
    ("<value>10.50</value>", "<value>10.50<other/>0</value>"),
])
def test_xml_singletons_cannot_manufacture_another_buyer(tmp_path, before, after):
    # 错误行不能凑足人数，也不能在原件入口留下有效或排除回执。
    row = filing(2, 2)
    assert row["xml"].count(before) == 1
    row["xml"] = row["xml"].replace(before, after)
    path = tmp_path / "original.txt"
    path.write_text(submission(2, 2).replace(before, after), encoding="utf-8")
    with pytest.raises(ValueError, match="XML"):
        radar.import_edgar_form4(STAMP, path=path)
    assert not radar._database().exists()
    with pytest.raises(ValueError, match="第 2 行"):
        load(filing(), row)
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT COUNT(*) FROM form4_scans").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM discovery_candidates").fetchone() == (0,)


def test_xml_singletons_allow_multiple_purchases_footnotes_and_split_text():
    row = filing()
    start, end = "<nonDerivativeTransaction>", "</nonDerivativeTransaction>"
    tx = start + row["xml"].split(start)[1].split(end)[0] + end
    # XML 注释不是文本结尾，合法脚注与另一笔交易也不属于同一数值。
    extra = tx.replace("10.50", "1<!--备注-->2.50").replace(
        "</transactionShares>", '<footnoteId id="F1"/><footnoteId id="F2"/></transactionShares>',
    )
    row["xml"] = row["xml"].replace(tx, tx + extra)
    assert load(row)["inserted_filings"] == 1
    with closing(sqlite3.connect(radar._database())) as db:
        assert db.execute("SELECT seq,amount FROM discovery_candidates ORDER BY seq").fetchall() == [
            (0, "210.00"), (1, "250.00"),
        ]


def test_missing_owner_cannot_reserve_a_filing():
    record = filing()
    record["xml"] = record["xml"].replace("reportingOwner", "missingOwner")
    with pytest.raises(ValueError, match="第 1 行"):
        load(record)
    assert load(filing())["inserted_filings"] == 1


@pytest.mark.parametrize("stamp", [
    "2026-12-30T21:00:00+00:60", "2026-12-30T21:00:00-14:01", "9998-12-31T00:00:00Z",
])
def test_invalid_offset_and_future_publication_times_are_rejected(tmp_path, stamp):
    with pytest.raises(ValueError):
        load(filing(filed_at=stamp))
    source = tmp_path / "filing.txt"
    source.write_text(submission(), encoding="utf-8")
    with pytest.raises(ValueError):
        radar.import_edgar_form4(stamp, path=source)


def test_joint_filing_and_derivative_do_not_create_buyers():
    joint = filing()
    joint["xml"] = joint["xml"].replace("<nonDerivativeTable>", "<reportingOwner/><nonDerivativeTable>")
    derivative = filing(2)
    derivative["xml"] = derivative["xml"].replace("nonDerivative", "derivative")
    assert load(joint, derivative)["skipped_filings"] == 2


def test_same_symbol_is_not_same_issuer_and_cik_padding_is_ignored():
    load(filing(), filing(2, 2, issuer=89), filing(3, "0000000001"))
    assert radar.get_discovery_radar(as_of=STAMP)["candidates"] == []


@pytest.mark.parametrize("changes", [
    {"xml": "<!DOCTYPE x><ownershipDocument/>"}, {"filed_at": "2026-12-30"},
    {"xml": "<ownershipDocument>"}, {"accession": "bad"}, {"filed_at": "2025-01-02T00:00:00Z"},
])
def test_invalid_records_fail_closed(changes):
    with pytest.raises(ValueError, match="第 1 行"):
        load({**filing(), **changes})


@pytest.mark.parametrize("kwargs", [
    {"min_score": 1}, {"min_score": True}, {"window_days": 91}, {"as_of": "2026-12-30"},
    {"signal_types": ["unsupported"]},
    {"as_of": "0001-01-01T00:00:00Z"}, {"as_of": "9999-12-31T23:59:59-05:00"},
])
def test_invalid_queries(kwargs):
    with pytest.raises(ValueError):
        radar.get_discovery_radar(**kwargs)


def test_cli_mcp_agree(monkeypatch, capfd):
    from openinvest import cli
    from openinvest.connectors import mcp_server

    load(filing(), filing(2, 2))
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "discovery-radar", "--as-of", STAMP])
    cli.main()
    assert json.loads(capfd.readouterr().out) == mcp_server.get_discovery_radar(as_of=STAMP)


@pytest.mark.parametrize("mode", ["INVEST_ADVISORY_MODE", "INVEST_API_BASE"])
def test_restricted_modes_do_not_create_database(monkeypatch, mode):
    from openinvest import cli

    monkeypatch.setenv(mode, "1" if mode == "INVEST_ADVISORY_MODE" else "https://example.invalid")
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "import-form4", "no_file.jsonl"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert not radar._database().exists()


def submission(seq=1, owner=1, accepted="20261230160000", day="20261230", **kwargs):
    """模拟一份 EDGAR 完整申报，保留头部与 XML 中两套独立的身份信息。"""
    row = filing(seq, owner, **kwargs)
    return f"""<SEC-DOCUMENT>{row['accession']}.txt : {day}
<SEC-HEADER>{row['accession']}.hdr.sgml : {day}
<ACCEPTANCE-DATETIME>{accepted}
ACCESSION NUMBER:\t{row['accession']}
CONFORMED SUBMISSION TYPE:\t4
PUBLIC DOCUMENT COUNT:\t1
FILED AS OF DATE:\t{day}
REPORTING-OWNER:
    CENTRAL INDEX KEY: {owner:010d}
ISSUER:
    CENTRAL INDEX KEY: 0000000088
</SEC-HEADER>
<DOCUMENT>
<TYPE>4
<SEQUENCE>1
<FILENAME>form4.xml
<TEXT>
<XML>
<?xml version="1.0"?>
{row['xml']}
</XML>
</TEXT>
</DOCUMENT>
</SEC-DOCUMENT>"""


@pytest.mark.parametrize("code", ["P", "M"])
def test_native_replay_completes_missing_header_once(tmp_path, code):
    # 先导入无文件头的 JSONL，再由相同原件补全。第三次提交不能悄悄换接收时间。
    load(filing(code=code))
    path = tmp_path / "filing.txt"
    path.write_text(submission(code=code), encoding="utf-8")
    radar.import_edgar_form4(STAMP, path=path)
    load(filing(code=code))
    with sqlite3.connect(radar._database()) as db:
        assert db.execute("SELECT filing_day, accepted_at, basis FROM form4_scans").fetchall() == [
            ("2026-12-30", "2026-12-30T21:00:00+00:00", "verified"),
        ]
    path.write_text(submission(code=code, accepted="20261230155959"), encoding="utf-8")
    with pytest.raises(ValueError, match="冲突"):
        radar.import_edgar_form4(STAMP, path=path)


def test_non_utf8_ignored_edgar_exhibit_does_not_discard_primary_or_digest(tmp_path):
    path = tmp_path / "filing.txt"
    original = submission().encode("utf-8")
    extra = b"<DOCUMENT>\n<TYPE>EX-24\n<TEXT>Signer \x92\xa0\n</TEXT>\n</DOCUMENT>\n"
    data = original.replace(b"COUNT:\t1", b"COUNT:\t2").replace(b"</SEC-DOCUMENT>", extra + b"</SEC-DOCUMENT>")
    path.write_bytes(data)
    assert radar.import_edgar_form4(STAMP, path=path)["inserted_filings"] == 1
    assert radar.import_edgar_form4(STAMP, path=path)["duplicate_filings"] == 1
    path.write_bytes(data.replace(b"Signer \x92", b"Signer \x93"))
    with pytest.raises(ValueError):
        radar.import_edgar_form4(STAMP, path=path)


def test_non_utf8_in_primary_edgar_xml_still_rejected(tmp_path):
    path = tmp_path / "filing.txt"
    data = submission().encode("utf-8").replace(b"<issuerTradingSymbol>DEMO", b"<issuerTradingSymbol>DEMO\x92")
    assert b"\x92" in data
    path.write_bytes(data)
    with pytest.raises(ValueError):
        radar.import_edgar_form4(STAMP, path=path)
    assert not radar._database().exists()


def test_native_file_replay_and_cross_format_identity(tmp_path):
    source = tmp_path / "filing.txt"
    source.write_bytes(submission().replace("\n", "\r\n").encode("utf-8-sig"))
    report = radar.import_edgar_form4(STAMP, path=source)
    assert report["accepted_at"] == report["filed_at"] == "2026-12-30T21:00:00+00:00"
    assert report["issuer_cik"] == "0000000088"
    assert load(filing())["duplicate_filings"] == 1
    source.write_text(submission(2, 2, accepted="20261230160100"), encoding="utf-8")
    delayed = "2026-12-30T16:04:00-05:00"
    assert radar.import_edgar_form4(delayed, path=source)["inserted_filings"] == 1
    assert radar.import_edgar_form4(delayed, path=source)["duplicate_filings"] == 1
    assert radar.get_discovery_radar(as_of="2026-12-30T21:03:59Z")["candidates"] == []
    row, = radar.get_discovery_radar(as_of=delayed)["candidates"]
    assert row["score"] == 2 and row["reported_value"] == "420.00"
    with pytest.raises(ValueError, match="冲突"):
        radar.import_edgar_form4("2026-12-30T21:01:00Z", path=source)
    assert radar.get_discovery_radar(as_of="2026-12-30T21:03:59Z")["candidates"] == []


@pytest.mark.parametrize("old,new", [
    ("000001.txt", "000002.txt"), ("000001.hdr", "000002.hdr"),
    ("SUBMISSION TYPE:\t4", "SUBMISSION TYPE:\t4/A"), ("<TYPE>4", "<TYPE>4/A"),
    ("<documentType>4", "<documentType>4/A"), ("DOCUMENT COUNT:\t1", "DOCUMENT COUNT:\t2"),
    ("<XML>", "<XML><XML>"), ("</SEC-DOCUMENT>", ""), ("</XML>", ""),
    ("<ACCEPTANCE-DATETIME>", ""), ("20261230160000", "20261230160001"),
    ("FILED AS OF DATE:\t20261230", "FILED AS OF DATE:\t20261231"),
    ("CENTRAL INDEX KEY: 0000000088", "CENTRAL INDEX KEY: 0000000089"),
    ("CENTRAL INDEX KEY: 0000000001", "CENTRAL INDEX KEY: 0000000002"),
    ("<ownershipDocument>", "<!DOCTYPE x><ownershipDocument>"),
    ("</ownershipDocument>", ""), ("<issuerCik>88", "<issuerCik>89"),
])
def test_wrong_or_incomplete_edgar_files_are_rejected(tmp_path, old, new):
    source = tmp_path / "filing.txt"
    assert old in submission()
    source.write_text(submission().replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError):
        radar.import_edgar_form4(STAMP, path=source)
    assert not radar._database().exists()


def with_large_image(data: bytes, size=2_500_000) -> bytes:
    # 仅添加一份模拟的大图，不解码图像。主文档仍为短小的完整 Form 4。
    appendix = b"<DOCUMENT>\n<TYPE>GRAPHIC\n<TEXT>\n" + b"x" * size + b"\n</TEXT>\n</DOCUMENT>\n"
    return data.replace(b"COUNT:\t1", b"COUNT:\t2").replace(b"</SEC-DOCUMENT>", appendix + b"</SEC-DOCUMENT>")


def test_attachment_does_not_expand_primary_or_jsonl_limit(tmp_path):
    path = tmp_path / "huge.txt"
    # 以实际字节数限定 XML，中文的字符数小于阈值也不能越界。
    payload = submission().replace("<ownershipDocument>", "<ownershipDocument>" + "行" * 750_000)
    path.write_bytes(payload.encode("utf8"))
    with pytest.raises(ValueError, match="2 MiB"):
        radar.import_edgar_form4(STAMP, path=path)
    path.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="2 MiB"):
        radar.import_form4(path)


def test_large_graphic_online_and_offline_are_identical(tmp_path, sec_download):
    calls, reply = sec_download
    payload = with_large_image(submission().encode())
    reply._content = payload
    path = tmp_path / "large-image.txt"
    path.write_bytes(payload)
    report = radar.import_edgar_form4(STAMP, from_sec=("88", filing()["accession"]))
    assert report["inserted_filings"] == 1 and len(calls) == 1
    assert radar.import_edgar_form4(STAMP, path=path)["duplicate_filings"] == 1


def test_limits_and_summer_time(tmp_path):
    source = tmp_path / "filing.txt"
    source.write_bytes(b"X" * (radar.MAX_SUBMISSION + 1))
    with pytest.raises(ValueError, match="4 MiB"):
        radar.import_edgar_form4(STAMP, path=source)
    source.write_text(submission(accepted="20260701160000", day="20260701", date="2026-06-30"), encoding="utf-8")
    result = radar.import_edgar_form4("2026-07-01T20:01:00Z", path=source)
    assert result["accepted_at"] == "2026-07-01T20:00:00+00:00"


@pytest.fixture
def sec_download(monkeypatch):
    from openinvest.services import supply_chain_discovery as sec

    calls = []
    reply = requests.Response()
    reply.status_code = 200
    reply._content = submission().encode()
    reply._content_consumed = True

    def get(session, url, **kwargs):
        calls.append((url, dict(session.headers), kwargs))
        return reply

    monkeypatch.setattr(sec, "_SEC_PACER", sec._SecPacer())
    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setenv("OPENINVEST_SEC_USER_AGENT", "DiscoveryTests/1.0 filings@issue642-fixture.dev")
    return calls, reply


def test_cli_download_only_from_edgar_and_match_local_file(sec_download, monkeypatch, capfd, tmp_path):
    from openinvest import cli

    calls, _ = sec_download
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "import-form4", "--from-sec", "88",
                                      filing()["accession"], "--filed-at", STAMP])
    cli.main()
    result = json.loads(capfd.readouterr().out)
    url = "https://www.sec.gov/Archives/edgar/data/88/000000008826000001/0000000088-26-000001.txt"
    assert result["source_url"] == url and result["inserted_filings"] == 1
    (source, headers, options), = calls
    assert source == url and headers["User-Agent"].startswith("DiscoveryTests/")
    assert headers["Accept"] == "text/plain" and not options["allow_redirects"]
    assert options["stream"] and max(options["timeout"]) <= 4
    path = tmp_path / "local.txt"
    path.write_text(submission(), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["openinvest", "import-form4", "--edgar", str(path), "--filed-at", STAMP])
    cli.main()
    assert json.loads(capfd.readouterr().out)["duplicate_filings"] == 1
    assert len(calls) == 1


@pytest.mark.parametrize("issuer,accession,stamp", [
    ("../88", "0000000088-26-000001", STAMP), ("88", "https://example.invalid", STAMP),
    ("88", "0000000088-26-000001", None), ("88", "0000000088-26-000001", "2026-12-30"),
    ("88", "0000000088-26-000001", "9998-12-31T00:00:00Z"),
])
def test_invalid_download_parameters_make_no_requests(sec_download, issuer, accession, stamp):
    calls, _ = sec_download
    with pytest.raises(ValueError):
        radar.import_edgar_form4(stamp, from_sec=(issuer, accession))
    assert calls == [] and not radar._database().exists()


def test_download_requires_declared_contact(sec_download, monkeypatch):
    monkeypatch.delenv("OPENINVEST_SEC_USER_AGENT")
    with pytest.raises(ValueError, match="OPENINVEST_SEC_USER_AGENT"):
        radar.import_edgar_form4(STAMP, from_sec=("88", filing()["accession"]))
    assert not sec_download[0] and not radar._database().exists()


@pytest.mark.parametrize("mode", ["INVEST_ADVISORY_MODE", "INVEST_API_BASE"])
def test_download_unavailable_in_restricted_modes(sec_download, monkeypatch, mode, capfd):
    from openinvest import cli

    monkeypatch.setenv(mode, "1" if mode == "INVEST_ADVISORY_MODE" else "https://example.invalid")
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "argv", ["openinvest", "import-form4", "--from-sec", "88",
                                      filing()["accession"], "--filed-at", STAMP])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1 and not sec_download[0] and not radar._database().exists()


def test_no_ambiguous_selection_of_file_or_network(sec_download, tmp_path):
    with pytest.raises(ValueError, match="输入源"):
        radar.import_edgar_form4(STAMP)
    with pytest.raises(ValueError, match="输入源"):
        radar.import_edgar_form4(STAMP, path=tmp_path / "bad", from_sec=("88", filing()["accession"]))
    assert not sec_download[0] and not radar._database().exists()


@pytest.mark.parametrize("problem", ["issuer", "accession", "redirect", "oversize", "rate_limit"])
def test_untrusted_downloads_cannot_create_database(sec_download, problem):
    calls, reply = sec_download
    if problem == "redirect":
        reply.status_code = 302
        reply.headers["Location"] = "https://example.invalid/redirect"
    if problem == "rate_limit":
        reply.status_code = 429
        reply.headers["Retry-After"] = "600"
    if problem == "oversize":
        reply._content = b"X" * (radar.MAX_SUBMISSION + 1)
    with pytest.raises(ValueError):
        radar.import_edgar_form4(STAMP, from_sec=(
            "89" if problem == "issuer" else "88", filing(2 if problem == "accession" else 1)["accession"],
        ))
    assert len(calls) == 1 and not radar._database().exists()


@pytest.mark.parametrize("code", ["P", "M"])
def test_original_digest_prevents_replacing_shares_at_the_same_total(tmp_path, code):
    path = tmp_path / "filing.txt"
    original = submission(price="10.50", shares="20", code=code).encode()
    path.write_bytes(original)
    radar.import_edgar_form4(STAMP, path=path)
    path.write_bytes(submission(price="5.25", shares="40", code=code).encode())
    with pytest.raises(ValueError, match="原件.*摘要"):
        radar.import_edgar_form4(STAMP, path=path)
    path.write_bytes(original)
    result = radar.import_edgar_form4(STAMP, path=path)
    assert result["inserted_filings"] == 0


def test_original_digest_accepts_utf8_bom_and_windows_newlines_only(tmp_path):
    path = tmp_path / "filing.txt"
    source = submission()
    path.write_bytes(source.encode())
    radar.import_edgar_form4(STAMP, path=path)
    path.write_bytes(source.replace("\n", "\r\n").encode("utf-8-sig"))
    assert radar.import_edgar_form4(STAMP, path=path)["duplicate_filings"] == 1
    path.write_bytes(source.replace("form4.xml", "replaced.xml").replace("\n", "\r\n").encode("utf-8-sig"))
    with pytest.raises(ValueError, match="原件.*摘要"):
        radar.import_edgar_form4(STAMP, path=path)
