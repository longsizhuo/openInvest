"""合成申报验证，不连接 SEC 或任何用户账本。"""
from __future__ import annotations

import json
import sys

import pytest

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
])
def test_excluded_transactions(fields):
    assert load(filing(**fields))["skipped_filings"] == 1


def test_conflicting_replay_rolls_back():
    load(filing())
    with pytest.raises(ValueError, match="冲突"):
        load(filing(2, 2), filing(price="15.1"))
    assert radar.get_discovery_radar(as_of=STAMP)["candidates"] == []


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
