"""holdings_import:无 LLM key 报错 + kind 映射 + commit 非破坏(只加新/不覆盖)。
跑:uv run pytest tests/test_holdings_import.py -q"""
from contextlib import contextmanager

import pytest

from openinvest.services.holdings_import import (
    _normalize_holding,
    commit_parsed,
    enrich_fund_holdings,
    parse_holdings,
)
from openinvest.utils.eastmoney_fund import FundNavSnapshot


class FakePM:
    """只实现 commit_parsed 用到的两个接口。"""
    def __init__(self, state):
        self.state = state
        self.reloaded = False

    @contextmanager
    def with_portfolio_tx(self):
        yield self.state

    def _reload(self):
        self.reloaded = True


def test_parse_holdings_no_key_raises(monkeypatch):
    monkeypatch.setattr("openinvest.utils.llm.get_llm_config_safe", lambda *a, **k: (None, "", "", ""))
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        parse_holdings("510300 ETF 3000股")


def test_normalize_kind_and_defaults():
    h = _normalize_holding({"symbol": "AAPL", "kind": "stock", "units": "5"})
    assert h["kind"] == "equity"                 # parser 出 stock → schema 要 equity
    assert h["unit_label"] == "股" and h["cost_currency"] == "CNY" and h["channel"] == "未指定"
    assert h["display_name"] == "AAPL"
    assert _normalize_holding({"symbol": "X", "kind": "weird", "units": 1})["kind"] == "other"


def test_portfolio_schema_migrates_legacy_stock_kind():
    from openinvest.core.schemas import validate_portfolio

    out = validate_portfolio({
        "schema_version": 2,
        "cash": {},
        "holdings": [{
            "symbol": "TEST.SS",
            "kind": "stock",
            "units": 100,
            "avg_cost": 10.0,
            "cost_currency": "CNY",
        }],
    })

    assert out["holdings"][0]["kind"] == "equity"


def test_fund_enrichment_derives_units_and_avg_cost(monkeypatch):
    monkeypatch.setattr(
        "openinvest.utils.eastmoney_fund.fetch_fund_nav",
        lambda symbol: FundNavSnapshot(
            code="123456", nav=2.0, nav_date="2026-01-05", is_stale=False,
        ),
    )
    parsed = enrich_fund_holdings({
        "cash": {},
        "holdings": [{
            "symbol": "123456.SZ", "kind": "fund", "units": 0, "avg_cost": 0,
            "market_value": 10000.0, "pnl": -1000.0,
            "display_name": "Demo Fund",
        }],
    })
    h = parsed["holdings"][0]
    assert h["symbol"] == "FUND:123456"
    assert h["proxy_kind"] == "eastmoney_fund"
    assert h["units"] == pytest.approx(5000.0)
    assert h["avg_cost"] == pytest.approx(2.2)      # (10000 + 1000) / 5000
    assert h["nav_date_at_import"] == "2026-01-05"
    assert "warnings" not in parsed

    normalized = _normalize_holding(h)
    assert normalized["symbol"] == "FUND:123456"
    assert normalized["proxy_kind"] == "eastmoney_fund"
    assert normalized["kind"] == "fund"


def test_fund_enrichment_preserves_input_but_never_books_zero_when_nav_unavailable(monkeypatch):
    """两个净值源都挂（真实 requests 层失败，走 fetch_fund_nav 兜底链）→ 不编份额，但必须点名告警。"""
    import requests

    from openinvest.utils import eastmoney_fund as emf

    emf.clear_nav_cache()
    urls = []

    def down(url, **kw):
        urls.append(url)
        raise requests.Timeout("read timeout")

    monkeypatch.setattr(emf.requests, "get", down)
    parsed = enrich_fund_holdings({"cash": {}, "holdings": [
        {"symbol": "123456", "kind": "fund", "units": 0, "avg_cost": 0,
         "market_value": 10000.0, "pnl": -1000.0, "display_name": "Demo Fund"},
        {"symbol": "510300.SS", "kind": "etf", "units": 100, "avg_cost": 4.2},
    ]})
    assert parsed["holdings"][0]["units"] == 0 and parsed["holdings"][0]["avg_cost"] == 0
    assert len(urls) == 2                                   # lsjz + pingzhongdata 都试过
    [w] = parsed["warnings"]                                # 只点名没换算成的那只
    assert w.startswith("fund not converted: FUND:123456")
    assert "Demo Fund" in w and "10,000.00" in w and "未入账" in w and "--force" not in w
    pm = FakePM({"holdings": [], "cash": {}})
    summary = commit_parsed(pm, parsed)
    assert summary["added_holdings"] == ["510300.SS"]
    assert "FUND:123456" in summary["rejected_holdings"]
    assert [row["symbol"] for row in pm.state["holdings"]] == ["510300.SS"]


def test_commit_non_destructive():
    pm = FakePM({"holdings": [{"symbol": "GC=F", "units": 10}], "cash": {"CNY": 5000}})
    parsed = {
        "holdings": [
            {"symbol": "GC=F", "kind": "metal", "units": 99},                                  # 已存在 → skip
            {"symbol": "510300.SS", "kind": "stock", "units": 3000, "avg_cost": 4.2, "cost_currency": "cny"},  # 新 → add
        ],
        "cash": {"CNY": 99999, "AUD": 300},  # CNY 已有>0 → skip;AUD 新 → set
    }
    s = commit_parsed(pm, parsed)

    assert s["added_holdings"] == ["510300.SS"]
    assert s["skipped_holdings"] == ["GC=F"]
    assert s["cash_set"] == {"AUD": 300.0}
    assert s["cash_skipped"] == {"CNY": 99999.0}

    # 已存在 GC=F 的 units 没被覆盖
    gc = next(h for h in pm.state["holdings"] if h["symbol"] == "GC=F")
    assert gc["units"] == 10
    # 新加 510300 kind 映射 + 币种大写
    new = next(h for h in pm.state["holdings"] if h["symbol"] == "510300.SS")
    assert new["kind"] == "equity" and new["cost_currency"] == "CNY"
    # cash:CNY 不动、AUD 新填
    assert pm.state["cash"]["CNY"] == 5000 and pm.state["cash"]["AUD"] == 300.0
    assert pm.reloaded


def test_commit_skips_legacy_bare_code_and_suffixes_new_rows():
    # 老账本裸码 510300 再导入 510300 → 已有，跳过；新的裸码补交易所后缀
    pm = FakePM({"holdings": [{"symbol": "510300", "kind": "etf", "units": 100}], "cash": {}})
    s = commit_parsed(pm, {"holdings": [{"symbol": "510300", "kind": "etf", "units": 999},
                                        {"symbol": "159915", "kind": "etf", "units": 10}]})
    assert s["skipped_holdings"] == ["510300.SS"] and s["added_holdings"] == ["159915.SZ"]
    assert [(h["symbol"], h["units"]) for h in pm.state["holdings"]][0] == ("510300", 100)


def test_commit_rejects_usd_ounce_gold_but_keeps_other_rows():
    """#462：黄金按 USD/盎司解析 → 与 buy 同一道 gold_booking 闸拒收；整批不失败，其他行照常入账。"""
    pm = FakePM({"holdings": [], "cash": {}})
    s = commit_parsed(pm, {"holdings": [
        {"symbol": "GC=F", "kind": "metal", "units": 2, "avg_cost": 2300, "cost_currency": "USD", "unit_label": "盎司"},
        {"symbol": "510300.SS", "kind": "etf", "units": 3000, "avg_cost": 4.2},
    ]})
    assert s["added_holdings"] == ["510300.SS"]
    assert "CNY" in s["rejected_holdings"]["GC=F"]
    assert "existing" in s["rejected_holdings"]["GC=F"]   # 已有仓位补录提示，照抄不会二次扣现金
    assert [h["symbol"] for h in pm.state["holdings"]] == ["510300.SS"]


def test_commit_books_cny_gram_gold_with_proxy_kind():
    pm = FakePM({"holdings": [], "cash": {}})
    s = commit_parsed(pm, {"holdings": [
        {"symbol": "GC=F", "kind": "stock", "units": 5, "avg_cost": 880, "cost_currency": "CNY", "unit_label": "g"},
    ]})
    assert s["added_holdings"] == ["GC=F"] and s["rejected_holdings"] == {}
    gold = pm.state["holdings"][0]
    assert gold["proxy_kind"] == "gold_cny_per_gram" and gold["kind"] == "metal" and gold["unit_label"] == "克"


@pytest.mark.parametrize("quantity", [None, "", " ", 0, -1, "0.00", True, False, "bad", "nan", "inf", 10**400])
def test_invalid_quantities_are_never_booked(quantity):
    pm = FakePM({"cash": {"CNY": 12}, "holdings": []})
    parsed = {"holdings": [{"symbol": "510300", "kind": "etf", "units": quantity, "market_value": 10000}]}
    for preview in (True, False):
        report = commit_parsed(pm, parsed, dry_run=preview)
        assert not report["added_rows"] and "510300.SS" in report["rejected_holdings"]
        assert report["status"] == "validation_failed"
    assert pm.state == {"cash": {"CNY": 12}, "holdings": []} and not pm.reloaded


def test_import_requires_a_symbol_and_does_not_trust_preview_flags():
    pm = FakePM({"cash": {}, "holdings": []})
    result = commit_parsed(pm, {"holdings": [{"units": 1}, {"symbol": "ABC", "units": 0}],
                                "rejected_holdings": {}})
    assert set(result["rejected_holdings"]) == {"row 1", "ABC"}
    assert result["status"] == "validation_failed" and not pm.reloaded


@pytest.mark.parametrize("cash", [{}, {"USD": 0}, {"CNY": 100}])
def test_amount_only_rejection_keeps_ledger_and_retry_key_available(cash):
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.portfolio_manager import PortfolioManager

    store = MemoryStore()
    store.write("user", "user", {"display_name": "fixture"}, "")
    store.write("strategy", "strategy", {"target_assets": []}, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {"CNY": 73}, "holdings": []}, "")
    pm = PortfolioManager(store)
    before = store.path_of("portfolio").read_bytes()
    row = {"symbol": "510300", "kind": "etf", "market_value": 10000}
    for preview in (True, False):
        rejected = commit_parsed(pm, {"cash": cash, "holdings": [row]}, dry_run=preview, idempotency_key="correct-me")
        assert rejected["status"] == "validation_failed" and rejected["cash_set"] == {}
        assert rejected["added_holdings"] == [] and "510300.SS" in rejected["rejected_holdings"]
        assert store.path_of("portfolio").read_bytes() == before
    good = {"holdings": [{**row, "units": "25", "avg_cost": 400}]}
    assert commit_parsed(pm, good, idempotency_key="correct-me")["added_holdings"] == ["510300.SS"]
    assert commit_parsed(pm, good, idempotency_key="correct-me")["status"] == "duplicate"
    pm = PortfolioManager(store)
    assert [(h["symbol"], h["units"]) for h in pm.holdings] == [("510300.SS", 25.0)]
    assert pm.cash_amount("CNY") == 73 and store.read_history() == []


def test_mixed_rows_do_not_reserve_symbols_or_replace_existing_positions():
    original = [{"symbol": "AAA", "units": 0, "is_tracking_only": True},
                {"symbol": "FUND:110020", "units": 0, "kind": "fund"}]
    pm = FakePM({"cash": {}, "holdings": original[:]})
    summary = commit_parsed(pm, {"holdings": [
        {"symbol": "AAA", "units": 4},
        {"symbol": "FUND:110020", "kind": "fund", "units": 10},
        {"symbol": "BTC-USD", "kind": "crypto", "market_value": 199},
        {"symbol": "BTC-USD", "kind": "crypto", "units": "0.0001"},
    ], "cash": {"CNY": 19}})
    assert summary["added_holdings"] == ["BTC-USD"] and "BTC-USD" in summary["rejected_holdings"]
    assert summary["skipped_holdings"] == ["AAA", "FUND:110020"]
    assert summary["skipped_zero_units"] == ["AAA", "FUND:110020"]
    assert pm.state["holdings"][:2] == original
    assert pm.state["holdings"][-1]["units"] == 0.0001 and pm.state["cash"] == {"CNY": 19.0}


@pytest.mark.parametrize("nav", [None, 0.0, -1.0, float("inf"), float("nan"), 10**10])
def test_fund_invalid_nav_or_zero_after_rounding_is_not_written(monkeypatch, nav):
    value = None if nav is None else FundNavSnapshot(code="123456", nav=nav, nav_date="2026-01-05", is_stale=False)
    monkeypatch.setattr("openinvest.utils.eastmoney_fund.fetch_fund_nav", lambda symbol: value)
    row = {"symbol": "123456", "kind": "fund", "market_value": 42, "pnl": 0}
    parsed = enrich_fund_holdings({"holdings": [row]})
    pm = FakePM({"cash": {}, "holdings": []})
    assert "FUND:123456" in commit_parsed(pm, parsed)["rejected_holdings"]
    assert pm.state["holdings"] == [] and "未入账" in parsed["warnings"][0]


def test_stale_nav_cannot_supply_missing_units(monkeypatch):
    nav = FundNavSnapshot(code="123456", nav=2.0, nav_date="2026-01-01", is_stale=True)
    monkeypatch.setattr("openinvest.utils.eastmoney_fund.fetch_fund_nav", lambda _: nav)
    parsed = enrich_fund_holdings({"holdings": [{"symbol": "123456", "kind": "fund", "market_value": 42, "pnl": 0}]})
    assert commit_parsed(FakePM({}), parsed)["status"] == "validation_failed"


@pytest.mark.parametrize("bad", [False, -4, "oops", "nan", "inf"])
def test_fund_invalid_explicit_units_are_not_replaced_with_an_estimate(monkeypatch, bad):
    monkeypatch.setattr("openinvest.utils.eastmoney_fund.fetch_fund_nav", lambda _: pytest.fail("unexpected lookup"))
    row = {"symbol": "123456", "kind": "fund", "market_value": 42, "pnl": 0, "units": bad}
    parsed = enrich_fund_holdings({"holdings": [row]})
    assert "FUND:123456" in commit_parsed(FakePM({}), parsed)["rejected_holdings"]


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))


def test_import_preserves_borrowed_balance_even_with_invalid_rows():
    pm = FakePM({"cash": {"AUD": -100}, "holdings": []})
    result = commit_parsed(pm, {"holdings": [{"symbol": "ETF", "units": 0}], "cash": {"AUD": 5}})
    assert pm.state["cash"] == {"AUD": -100}
    assert result["status"] == "validation_failed"
    assert result["cash_skipped"] == {"AUD": 5}



@pytest.mark.parametrize("fields,nav_date", [
    ({"cost_currency": "USD", "pnl": 0}, "2026-01-05"),
    ({}, "2026-01-05"),
    ({"pnl": "nan"}, "2026-01-05"),
    ({"pnl": 42}, "2026-01-05"),
    ({"pnl": 0, "market_value_date": "2026-01-04"}, "2026-01-05"),
    ({"pnl": 0}, "2999-01-01"),
    ({"pnl": 0}, "not-a-date"),
])
def test_fund_conversion_requires_compatible_inputs(monkeypatch, fields, nav_date):
    nav = FundNavSnapshot(code="123456", nav=2.0, nav_date=nav_date, is_stale=False)
    monkeypatch.setattr("openinvest.utils.eastmoney_fund.fetch_fund_nav", lambda _: nav)
    row = {"symbol": "123456", "kind": "fund", "market_value": 42, **fields}
    parsed = enrich_fund_holdings({"holdings": [row]})
    assert "未入账" in parsed["warnings"][0]
    assert commit_parsed(FakePM({}), parsed)["status"] == "validation_failed"


def test_zero_pnl_is_valid_with_matching_valuation_date(monkeypatch):
    nav = FundNavSnapshot(code="123456", nav=2.0, nav_date="2026-01-05", is_stale=False)
    monkeypatch.setattr("openinvest.utils.eastmoney_fund.fetch_fund_nav", lambda _: nav)
    row = {"symbol": "123456", "kind": "fund", "market_value": 42, "pnl": 0, "market_value_date": nav.nav_date, "unit_label": "元"}
    enriched = enrich_fund_holdings({"holdings": [row]})["holdings"][0]
    assert enriched["units"] == 21 and enriched["avg_cost"] == 2 and enriched["unit_label"] == "份"


def test_import_matches_old_currency_alias_without_rewriting_debt():
    pm = FakePM({"cash": {" aud ": -100}, "holdings": []})
    report = commit_parsed(pm, {"cash": {"AUD": 5}, "holdings": [{"symbol": "ETF", "units": 1}]})
    assert report["cash_skipped"] == {"AUD": 5}
    assert pm.state["cash"] == {" aud ": -100}
    ambiguous = FakePM({"cash": {"aud": -100, "AUD": 5}, "holdings": []})
    with pytest.raises(ValueError, match="AUD"):
        commit_parsed(ambiguous, {"cash": {"AUD": 5}})



def test_fill_zero_cash_alias_is_visible_after_reload_and_deposit():
    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.portfolio_manager import PortfolioManager

    store = MemoryStore()
    store.write("user", "user", {"display_name": "T"}, "")
    store.write("strategy", "strategy", {"target_assets": []}, "")
    store.write("portfolio", "state", {"schema_version": 2, "cash": {" aud ": 0, "EUR": 2}, "holdings": []}, "")
    result = commit_parsed(PortfolioManager(store), {"cash": {"AUD": 5}}, idempotency_key="cash-alias")
    assert result["cash_set"] == {"AUD": 5}
    pm = PortfolioManager(store)
    assert pm.cash_amount("AUD") == 5 and pm.cash == {"AUD": 5, "EUR": 2}
    pm.deposit_cash("AUD", 1, idempotency_key="after-fill")
    assert PortfolioManager(store).cash == {"AUD": 6, "EUR": 2}
