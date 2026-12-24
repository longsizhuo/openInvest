"""issue #26 验收：确定性 entity→symbol 两层映射。

验收标准（issue 原文）：
- 含 "nasdaq" 实体的事件 → 持 NDQ.AX 的用户召回命中 + EVENT_STANCE(NDQ.AX) 有值
- 持 QQQ 的用户同样自动工作（通用，无用户特定 ticker 驱动）
- goldman 类词边界误伤防护沿用
- 虚构标的 tracks 声明可用（驱动链无硬编码）
"""
from __future__ import annotations

import pytest

from openinvest.services.symbol_map import canonical_symbols_for_entities, proxy_symbols_for


# ---------- 第一层：实体 → canonical ----------

def test_entities_nasdaq_maps_to_ndx():
    assert "^NDX" in canonical_symbols_for_entities(["nasdaq", "tech"])
    assert "^NDX" in canonical_symbols_for_entities(["nasdaq-100"])
    assert "^NDX" in canonical_symbols_for_entities(["ndx"])


def test_entities_gold_migrated():
    """黄金映射从 event_normalizer 迁入后行为不变"""
    assert "GC=F" in canonical_symbols_for_entities(["central_bank_gold", "gold"])
    assert "GC=F" in canonical_symbols_for_entities(["bullion"])


def test_entities_word_boundary_no_false_positive():
    """goldman ≠ gold；nasdaqish 这类不存在的词也不该命中"""
    assert canonical_symbols_for_entities(["goldman sachs", "banks"]) == []


def test_entities_sp500_and_dow():
    assert "^GSPC" in canonical_symbols_for_entities(["s&p 500"])
    assert "^GSPC" in canonical_symbols_for_entities(["spx"])
    assert "^DJI" in canonical_symbols_for_entities(["dow jones"])


# ---------- 第二层：用户标的 → 代理集合 ----------

def test_proxy_ndq_includes_ndx():
    assert proxy_symbols_for("NDQ.AX") == frozenset({"NDQ.AX", "^NDX"})


def test_proxy_qqq_works_same():
    """通用性：换一个用户持 QQQ，同样自动工作"""
    assert "^NDX" in proxy_symbols_for("QQQ")


def test_proxy_unknown_symbol_is_self_only():
    assert proxy_symbols_for("AAPL") == frozenset({"AAPL"})


def test_proxy_tracks_field_extends():
    """虚构标的 + strategy tracks 字段 → 驱动链无任何硬编码"""
    assert proxy_symbols_for("TRACK.AX", tracks="^TEST") == frozenset({"TRACK.AX", "^TEST"})
    assert proxy_symbols_for("TRACK.AX", tracks=["^T1", "^T2"]) == frozenset(
        {"TRACK.AX", "^T1", "^T2"})


def test_proxy_empty_graceful():
    assert proxy_symbols_for("") == frozenset()
    assert proxy_symbols_for(None) == frozenset()  # type: ignore[arg-type]


# ---------- 接线验收：normalizer 兜底 ----------

def test_normalizer_fallback_maps_nasdaq_event():
    from openinvest.services.event_normalizer import _sanitize_event

    ne = _sanitize_event({
        "idx": 0, "one_line_claim": "Nasdaq 100 rallies on chip earnings",
        "stance": "opportunity", "severity": "mid",
        "entities": ["nasdaq", "semis"],
        "affected_symbols": ["NVDA"],
    }, offset=0)
    assert "^NDX" in ne.event["affected_symbols"]
    assert "NVDA" in ne.event["affected_symbols"]  # 原有不丢


# ---------- 接线验收：recall aliases ----------

def test_recall_alias_matches_index_event(tmp_path):
    """标 ^NDX 的事件，持 NDQ.AX 的用户经 aliases 召回命中"""
    from datetime import datetime, timezone
    from openinvest.db.event_store import EventStore

    store = EventStore(db_path=tmp_path / "ev.db", embedding_dim=4)
    store.upsert_event({
        "one_line_claim": "Nasdaq 100 futures slide on rate fears",
        "event_type": "macro", "stance": "risk", "severity": "high",
        "source_reliability": "high",
        "ts": datetime.now(timezone.utc).isoformat(),
        "entities": ["nasdaq", "us_rates"],
        "affected_symbols": ["^NDX"],
    }, embedding=None)

    from openinvest.services.symbol_map import proxy_symbols_for
    hits = store.recall("NDQ.AX", aliases=sorted(proxy_symbols_for("NDQ.AX")))
    assert len(hits) == 1, "aliases 没让 NDQ.AX 命中 ^NDX 事件"
    # 不带 aliases 的旧行为：不命中（守对照）
    assert store.recall("NDQ.AX") == []


# ---------- 接线验收：per-asset EVENT_STANCE ----------

def test_event_stance_line_matches_proxied_event():
    from openinvest.utils.sentiment import event_stance_line_for_symbol

    brief = (
        "[2026-06-10T08:00:00+00:00] [risk/high] [^NDX] (sources: reuters)\n"
        "index event\n\n"
        "[2026-06-09T08:00:00+00:00] [opportunity/mid] [UNRELATED=F]\nother\n"
    )
    line = event_stance_line_for_symbol(brief, "NDQ.AX")
    assert line is not None and line.startswith("EVENT_STANCE(NDQ.AX): net risk")
    # QQQ 用户同样工作
    assert event_stance_line_for_symbol(brief, "QQQ") is not None
    # 无关标的不命中
    assert event_stance_line_for_symbol(brief, "AAPL") is None
    # 虚构标的 + tracks 声明
    line2 = event_stance_line_for_symbol(brief, "TRACK.AX", tracks="^NDX")
    assert line2 is not None and "EVENT_STANCE(TRACK.AX)" in line2


# ---------- 港股 ticker 归一化（补零写法信号丢失回归） ----------

def test_normalize_symbol_hk_zero_padding():
    """HKEX 补零写法必须归一成 yfinance 4 位写法。

    events.db 里同一标的的 4 位与补零 5 位写法长期并存，而 recall / event_watch
    触发闸都是精确字符串交集 → 补零那批对委员会不可见，曾因此丢过高严重度事件。
    """
    from openinvest.services.symbol_map import normalize_symbol

    assert normalize_symbol("01234.HK") == "1234.HK"
    assert normalize_symbol("1234.HK") == "1234.HK"
    assert normalize_symbol("00981.HK") == "0981.HK"
    assert normalize_symbol("700.HK") == "0700.HK"
    assert normalize_symbol("0700.HK") == "0700.HK"
    assert normalize_symbol("01234.hk") == "1234.HK"
    # 真 5 位代码（人民币柜台）不能被截断
    assert normalize_symbol("80737.HK") == "80737.HK"
    # 非港股原样（只 strip + upper）
    assert normalize_symbol(" gc=f ") == "GC=F"
    assert normalize_symbol("NDQ.AX") == "NDQ.AX"
    assert normalize_symbol("^NDX") == "^NDX"
    assert normalize_symbol("") == ""


@pytest.mark.parametrize("raw,expected", [
    ("BRK.B", "BRK-B"), (" brk.a ", "BRK-A"),
    ("BF.B", "BF-B"), ("CWEN.A", "CWEN-A"), ("BRK-B", "BRK-B"),
    ("SHEL.L", "SHEL.L"), ("7203.T", "7203.T"), ("ABC.V", "ABC.V"),
    ("BMW.F", "BMW.F"), ("NDQ.AX", "NDQ.AX"), ("0700.HK", "0700.HK"),
    ("BTC-USD", "BTC-USD"), ("GC=F", "GC=F"), ("FUND:110020", "FUND:110020"),
])
def test_class_share_normalization_preserves_exchange_suffixes(raw, expected):
    from openinvest.services.symbol_map import canonical_symbol, normalize_symbol
    assert normalize_symbol(raw) == expected
    assert normalize_symbol(expected) == expected
    assert canonical_symbol(raw) == expected


def test_class_share_resolution_preserves_existing_ledger_spelling():
    from openinvest.services.symbol_map import resolve_symbol
    assert resolve_symbol("BRK-B", [{"symbol": "BRK.B"}]) == "BRK.B"
    assert resolve_symbol("BRK.B", [{"symbol": "BRK-B"}]) == "BRK-B"


def test_normalizer_writes_canonical_hk_symbol():
    """归一化管道出口必须已经是 canonical 写法（入库前修，不留两种拼法）。"""
    from openinvest.services.event_normalizer import _sanitize_event

    ev = _sanitize_event({
        "idx": 0,
        "one_line_claim": "某港股公司季度净利同比大降",
        "stance": "risk", "severity": "high",
        "entities": ["examplecorp"], "affected_symbols": ["01234.HK"],
    }, offset=0)
    assert ev is not None
    assert ev.event["affected_symbols"] == ["1234.HK"]


# ---------- 同公司跨市场代码（港股 ↔ ADR/OTC）+ 沪深 300 ETF 批量 ----------

def test_listing_aliases_bidirectional():
    from openinvest.services.symbol_map import listing_aliases
    assert listing_aliases("9988.HK") == frozenset({"9988.HK", "BABA", "BABAF"})
    assert listing_aliases("BABA") == listing_aliases("9988.HK")
    assert listing_aliases("00700.HK") == frozenset({"0700.HK", "TCEHY", "TCTZF"})  # 补零写法先归一
    assert listing_aliases("AAPL") == frozenset({"AAPL"})
    assert listing_aliases("") == frozenset()


def test_proxy_includes_cross_listings_and_csi300_etfs():
    assert proxy_symbols_for("0700.HK") == frozenset({"0700.HK", "TCEHY", "TCTZF"})
    assert "9988.HK" in proxy_symbols_for("BABA")
    for etf in ("510310.SS", "159919.SZ"):
        assert proxy_symbols_for(etf) == frozenset({etf, "000300.SS"})


def test_recall_and_stance_match_adr_tagged_event(tmp_path):
    """打标 ADR 代码的事件，持港股上市的用户召回命中 + EVENT_STANCE 有值。"""
    from datetime import datetime, timezone
    from openinvest.db.event_store import EventStore
    from openinvest.utils.sentiment import event_stance_line_for_symbol

    store = EventStore(db_path=tmp_path / "ev.db", embedding_dim=4)
    store.upsert_event({
        "one_line_claim": "Regulator fines internet platform",
        "event_type": "regulatory", "stance": "risk", "severity": "high",
        "source_reliability": "high", "ts": datetime.now(timezone.utc).isoformat(),
        "entities": ["platform"], "affected_symbols": ["TCEHY"],
    }, embedding=None)
    assert len(store.recall("0700.HK", aliases=sorted(proxy_symbols_for("0700.HK")))) == 1
    brief = "[2026-06-10T08:00:00+00:00] [risk/high] [BABA] (sources: r)\nadr event\n"
    assert event_stance_line_for_symbol(brief, "9988.HK") is not None
    assert event_stance_line_for_symbol(brief, "0700.HK") is None


# ---------- canonical_symbol（入账写法：A 股裸码补后缀） ----------

@pytest.mark.parametrize("raw,kind,want", [
    ("510300", None, "510300.SS"),    # 沪场内基金
    ("600519", None, "600519.SS"),    # 沪股票
    ("900901", None, "900901.SS"),    # 沪 B 股
    ("113050", None, "113050.SS"),    # 沪可转债（1 开头但在沪市）
    ("159915", None, "159915.SZ"),    # 深场内基金
    ("000001", None, "000001.SZ"),
    ("300750", None, "300750.SZ"),
    ("000001", "fund", "000001"),     # 东财场外基金用裸码
    ("000001", "FUND", "000001"),
    (" 510300 ", "equity", "510300.SS"),
    ("510300.SS", None, "510300.SS"),
    ("0700.HK", None, "0700.HK"),
    ("700.hk", None, "0700.HK"),
    ("NVDA", None, "NVDA"),
    ("nvda", None, "NVDA"),
    ("GC=F", None, "GC=F"),
    ("FUND:000001", None, "FUND:000001"),
    ("830799", None, "830799"),       # 北交所不补
    ("12345", None, "12345"),
    ("", None, ""),
])
def test_canonical_symbol(raw, kind, want):
    from openinvest.services.symbol_map import canonical_symbol
    assert canonical_symbol(raw, kind) == want


def test_resolve_symbol_prefers_existing_spelling():
    from openinvest.services.symbol_map import resolve_symbol
    legacy = [{"symbol": "510300"}, {"symbol": "000001", "kind": "fund"}, {"symbol": "GC=F"}]
    assert resolve_symbol("510300", legacy) == "510300"          # 老账本裸码原样命中
    assert resolve_symbol("510300.SS", legacy) == "510300"       # 后缀写法也找到老行
    assert resolve_symbol("gc=f", legacy) == "GC=F"
    assert resolve_symbol("000001.SZ", legacy) == "000001.SZ"    # 场外基金裸码 ≠ 深市股票
    assert resolve_symbol("159915", legacy) == "159915.SZ"       # 没有 → canonical
    assert resolve_symbol("510300", [{"symbol": "510300.SS"}]) == "510300.SS"


from tests.integrity_helpers import reviewed_event_storage
import pytest

# These tests exercise storage/ranking/dispatch with explicitly reviewed fixtures.
pytestmark = pytest.mark.usefixtures("reviewed_event_storage")


# ---------- 裸 6 位中国代码补全（群聊 / 顾问里常只说"110011""603083"）----------

from openinvest.services.symbol_map import cn_code_candidates, find_target_asset, resolve_cn_code


def _must_not_lookup(code):
    pytest.fail(f"不该联网查 {code}")


@pytest.mark.parametrize("raw,is_fund,expected", [
    ("110011", True, "FUND:110011"),
    ("603083", False, "603083.SS"),
    ("300750", False, "300750.SZ"),
    ("000001", False, "000001.SZ"),
    ("000001", True, "FUND:000001"),   # 撞号：基金优先，想要股票写 000001.SZ
    ("159915", False, "159915.SZ"),     # 深市 ETF
    ("430047", False, "430047"),        # 未覆盖的首位（北交所等）原样
])
def test_resolve_bare_cn_code(raw, is_fund, expected):
    assert resolve_cn_code(raw, is_fund=lambda code: is_fund) == expected


@pytest.mark.parametrize("raw,expected", [
    ("600519.SH", "600519.SS"),
    ("FUND:110011", "FUND:110011"),
    ("000001.SZ", "000001.SZ"),
    ("700.hk", "0700.HK"),
    (" aapl ", "AAPL"),
])
def test_resolve_leaves_complete_symbols_alone(raw, expected):
    assert resolve_cn_code(raw, is_fund=_must_not_lookup) == expected


def test_cn_code_candidates_offline():
    assert cn_code_candidates("510300") == ["FUND:510300", "510300.SS"]
    assert cn_code_candidates("110011") == ["FUND:110011", "110011.SS"]
    assert cn_code_candidates("430047") == ["FUND:430047"]
    assert cn_code_candidates("600519.sh") == ["600519.SS"]
    assert cn_code_candidates("0700.HK") == ["0700.HK"]


def test_find_target_exact_match_wins():
    """已配置的用户行为不变：原样命中就用原样。"""
    assert find_target_asset([{"symbol": "110011"}], "110011") == ({"symbol": "110011"}, "110011")


def test_find_target_uses_whichever_form_the_user_configured():
    assets = [{"symbol": "FUND:110011"}, {"symbol": "510300.SS"}, {"symbol": "603083.SS"}]
    assert find_target_asset(assets, "110011") == ({"symbol": "FUND:110011"}, "FUND:110011")
    assert find_target_asset(assets, "510300") == ({"symbol": "510300.SS"}, "510300.SS")   # ETF 配的是场内写法
    assert find_target_asset(assets, "603083") == ({"symbol": "603083.SS"}, "603083.SS")
    assert find_target_asset(assets, "600000") == (None, "600000")


def test_advisory_committee_resolves_bare_fund_code(tmp_path, monkeypatch):
    """顾问模式（群聊）传裸 110011：行情层拿到的必须是 FUND:110011。"""
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    import requests

    from openinvest.core.memory_store import MemoryStore
    from openinvest.core.runner import session
    from openinvest.services import symbol_map

    seen = []
    monkeypatch.setattr(session, "is_advisory_mode", lambda: True)
    monkeypatch.setattr(session, "PortfolioManager", lambda: SimpleNamespace(store=MemoryStore()))
    monkeypatch.setattr(symbol_map, "_eastmoney_fund_exists", lambda code: code == "110011")

    def fake_history(symbol, period):
        seen.append(symbol)
        raise requests.ConnectionError("test provider offline")

    monkeypatch.setattr(session, "get_history_data", fake_history)
    out = session.run_committee_for_symbol("110011")
    assert seen == ["FUND:110011"] and "行情拉取失败" in out["error"]

    # The identical entry point must expose a local database fault rather
    # than returning the external provider's unavailable status.
    database = tmp_path / "malformed.sqlite"
    database.write_bytes(b"not a SQLite database")

    def broken_storage(symbol, period):
        with closing(sqlite3.connect(database)) as db:
            db.execute("SELECT name FROM sqlite_master").fetchall()

    monkeypatch.setattr(session, "get_history_data", broken_storage)
    with pytest.raises(sqlite3.DatabaseError):
        session.run_committee_for_symbol("110011")


def test_fund_profile_http_outage_never_reclassifies_fund_as_stock(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from requests import HTTPError
    from openinvest.services.symbol_map import resolve_cn_code
    from openinvest.utils import eastmoney_fund

    class Outage(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(503)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Outage) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(eastmoney_fund, "_JBGK_URL", f"http://127.0.0.1:{server.server_port}/{{code}}")
            with pytest.raises(HTTPError):
                resolve_cn_code("110011")
        finally:
            server.shutdown()
            thread.join()
