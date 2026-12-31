"""回测防穿越护栏（ADR/backtest）：_patch_tools_to_date 必须把【所有】行情读路径
截断到 decision_date 之前，否则 holdout 验证就被未来数据污染了。

⚠⚠⚠ 本测试 green ≠ 回测干净 ⚠⚠⚠
================================================================================
本测试只验【行尾时点】df.index.max() <= decision_date（显式未来 K 线不漏）。
它【结构上抓不到】真正的主泄漏——绝对价位 / 宏观点位指纹让记忆过历史的 LLM 反推
年代（ADR-022 T1）。归一化能压低但杀纪律规则（VIX>20=fear 吃绝对值），不可消除。

所以：**pre-cutoff（< 2024-12-31 训练截止）段永远是记忆污染的**，本测试对那一段
只做行尾时点的【一致性扫描】，不是、也不可能是"无泄漏"证明。唯一可信的预测/业绩验证
是 cutoff 之后的 holdout（见 scripts/backtest_committee.py --holdout）。

未来 agent 注意：看到本文件全绿就宣布"回测无泄漏"是【错的】——你证明的是
"没有显式未来 K 线 / 没有 prompt 里的字面日期"，不是"LLM 反推不出年代"。
================================================================================

历史教训：早期 patch 只拦 ef.get_history_data 包装层，path-profile / 汇率腿直读
MarketStore.get_history_df 那条没拦，仅靠"backtest 恰好没调 get_path_profile"才不漏。
本测试钉死根级截断，谁以后给 backtest 加了 prob_hint / reentry，这里就会红。
"""
import pandas as pd
import pytest

from scripts.backtest_committee import _patch_tools_to_date
import openinvest.utils.exchange_fee as ef
from openinvest.db.market_store import MarketStore

CUT = "2020-01-01"
_cut_ts = pd.Timestamp(CUT)

# 种子行情：CUT 两侧的工作日序列（bdate_range 避开周末幽灵闸），决议日 2020-02-14
# 之前 ≥30 行（run_one_day 的最小历史阈值），最晚一行远在 CUT 之后——
# "patch 内截断"与"patch 外恢复"两个方向都可断言。
# 价格 100+0.5i（最高 ~137）不含 "2020" 子串，不会误伤 prompt 年份断言。
_SEED_DAYS = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2019-11-01", "2020-02-13")]
_SEED_DAYS.append("2026-01-02")
_SEED_SYMS = ("GC=F", "^VIX", "^TNX", "DX-Y.NYB", "USDCNY=X")


@pytest.fixture
def seeded_tmp_store(monkeypatch, tmp_path):
    """tmp SQLite + 种子行情（issue #179 P1-D①）。

    此前这些测试 skipif 真实 db/ 无 GC=F 历史——CI 全新 clone 永远 skip，
    ADR-022 的 look-ahead 护栏等于没在 CI 执行过。DB_PATH 指到 tmp 后种数据，
    _patch_tools_to_date 是 MarketStore 类级 patch，对 tmp 实例同样生效。
    """

    from tests.backtest_workspace import bind_workspace, date_fixture_prices
    store = bind_workspace(monkeypatch, tmp_path)
    for sym in _SEED_SYMS:
        for i, d in enumerate(_SEED_DAYS):
            store.save_generic_price(sym, d, 100.0 + 0.5 * i)
    date_fixture_prices(store)

    def _no_network(*a, **kw):
        raise ConnectionError("yfinance disabled in test")

    monkeypatch.setattr(ef.yf, "Ticker", _no_network)
    return store


def test_wrapper_get_history_data_cut(seeded_tmp_store):
    with _patch_tools_to_date(CUT):
        df = ef.get_history_data("GC=F", "2y")
    assert df is not None and not df.empty
    assert df.index.max() <= _cut_ts, f"ef.get_history_data 泄漏未来: {df.index.max()}"


def test_root_store_cut_covers_pathprofile_and_fx(seeded_tmp_store):
    """根级 MarketStore.get_history_df 截断 —— path-profile / 汇率腿都走它。"""
    with _patch_tools_to_date(CUT):
        for sym in _SEED_SYMS:
            df = MarketStore().get_history_df(sym, days=100000)
            assert df is not None and not df.empty, f"{sym} 种子数据缺失（fixture 坏了）"
            assert df.index.max() <= _cut_ts, f"{sym} 根级读泄漏未来: {df.index.max()}"


def test_pathprofile_under_patch_is_cut(seeded_tmp_store):
    """直接验 get_path_profile（带 asof 与否都不能引入未来）——这是当年最脆的那条。"""
    from openinvest.core.regime_probability import get_path_profile
    with _patch_tools_to_date(CUT):
        get_path_profile("GC=F", "downtrend")  # 不传 asof，靠根级 patch 兜
    # 拿不到 profile 也算通过（无样本），关键是不能因为读到未来数据而"样本虚多"。
    full = MarketStore().get_history_df("GC=F", days=100000)
    assert full.index.max() > _cut_ts, "patch 未释放（污染了后续）"


def test_patch_released_after_context(seeded_tmp_store):
    with _patch_tools_to_date(CUT):
        pass
    df = MarketStore().get_history_df("GC=F", days=100000)
    assert df.index.max() > _cut_ts, "patch 退出后仍在截断（污染全局）"


# 选 2020-02-14：GC=F 当时 ~$1600，"2020"这个年份串不会撞上任何价位（彼时金价远未到
# $2020）→ 断言"prompt 不含 2020"才是干净的"无字面日期"检查，不会被价位误伤。
_LEAK_DATE = "2020-02-14"
_LEAK_YEAR = "2020"


def test_prompt_has_no_decision_date(seeded_tmp_store, monkeypatch, tmp_path):
    """dump 一个 backtest 日发给 4 角色的 prompt，锁住"prompt 里没有字面 decision_date"。

    做法：monkeypatch core.committee 的 _create_agent，返回一个不真调 LLM 的 stub，
    它截获每个角色的 system_prompt + user message（run() 收到的 context），再断言这两
    段文本里都【不含】decision_date 串（"2020-02-14" 和年份 "2020"）。这把"prompt 无
    日期"的现状钉住，防回归——以后谁把 decision_date 拼进 prompt（哪怕只是 debug 行），
    这里就红。

    ⚠ 但这【不】代表回测无泄漏：committee 收到的 market_data / regime_brief 里满是绝对
    价位与宏观点位，记忆过那段历史的 LLM 仍能反推年代（ADR-022 T1）。prompt 没有字面日期
    只是关掉了最蠢的一个泄漏通道，主泄漏（价位指纹）还在，结构上无法用断言消除。
    """
    import openinvest.core.committee.debate as debate

    captured: list[tuple[str, str, str]] = []  # (role, system_prompt, user_msg)

    class _StubAgent:
        def __init__(self, system_prompt: str, role: str):
            self._sys = system_prompt
            self._role = role

        def run(self, context: str) -> str:
            captured.append((self._role, self._sys, context))
            # 返回一个能被 parse_cio_memo 走通的最小 verdict，避免委员会半路抛异常
            # 而漏掉 CIO 那一份 prompt（我们要的是把 4 角色 prompt 都 dump 出来）。
            return "VERDICT: HOLD\nCONFIDENCE: 0.3\nALLOC: 0\nSIGNAL: HOLD\nSTRENGTH: weak"

    def _fake_create_agent(system_prompt, *, role="unknown", **_kw):
        return _StubAgent(system_prompt, role)

    # 钉 debate 命名空间（run_committee 在那里解析 _create_agent，patch façade 无效）。
    monkeypatch.setattr(debate, "_create_agent", _fake_create_agent)
    # macro 腿在 views.py 有自己的 `from agent_io import _create_agent` 绑定，
    # 只 patch debate 会漏——曾导致本测试每次真打一次 DeepSeek（本地烧额度，
    # CI 假 key 静默吞）。两个命名空间都钉死，macro prompt 一并纳入断言。
    import openinvest.core.committee.views as views
    monkeypatch.setattr(views, "_create_agent", _fake_create_agent)
    # 纵深防御：就算未来出现第三个绑定，也别让真 key 泄进测试进程
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    # 别污染真实 memory/.backtest/ —— persist 设成 no-op。
    import openinvest.core.committee as cc
    monkeypatch.setattr(cc, "_persist", lambda *a, **k: None)

    import scripts.backtest_committee as bt
    bt.run_one_day(_LEAK_DATE, ["GC=F"], resume=False)

    assert captured, "一份 prompt 都没截获 —— run_one_day 没走到 committee？"
    roles = {role for role, _, _ in captured}
    assert {"macro", "quant", "risk", "cio"} <= roles, f"缺角色 prompt，只拿到 {roles}"

    for role, sysp, user in captured:
        blob = f"{sysp}\n{user}"
        assert _LEAK_DATE not in blob, f"{role} prompt 漏了字面 decision_date {_LEAK_DATE}"
        assert _LEAK_YEAR not in blob, f"{role} prompt 漏了年份 {_LEAK_YEAR}（年代指纹）"


def test_macro_snapshot_obeys_decision_clock_and_restores_live_tools(seeded_tmp_store):
    import json
    from openinvest.capabilities import tools
    live = tools.TOOL_IMPL["get_macro_snapshot"]
    with _patch_tools_to_date(CUT):
        snap = json.loads(tools.execute_tool_call("get_macro_snapshot", {}))
        assert snap["as_of"] == f"{CUT}T23:59:59+00:00"
        assert snap["as_of_kind"] == "backtest_decision_day_utc"
        assert snap["vix"] is not None
        assert snap["observations"]["vix"]["last_bar"].startswith(CUT)
        assert snap["dxy"] is None  # daily source evidence is still required
    assert tools.TOOL_IMPL["get_macro_snapshot"] is live
    assert tools._impl_get_macro_snapshot is live


def test_prospective_macro_uses_live_clock(monkeypatch, seeded_tmp_store):
    from datetime import datetime, timezone
    from openinvest.capabilities import tools
    from scripts import backtest_committee as committee

    live = tools.TOOL_IMPL["get_macro_snapshot"]
    today = datetime.now().date().isoformat()
    token = committee._PROSPECTIVE_DAY.set(today)
    try:
        with _patch_tools_to_date(today, prospective=True), monkeypatch.context() as scope:
            assert tools.TOOL_IMPL["get_macro_snapshot"] is tools._impl_get_macro_snapshot is live
            scope.setattr(ef, "get_history_data", lambda *args: pd.DataFrame())
            before = datetime.now(timezone.utc).replace(microsecond=0)
            snap = tools.TOOL_IMPL["get_macro_snapshot"]()
            assert snap["as_of_kind"] == "snapshot_collected_at_not_market_observation"
            assert before <= datetime.fromisoformat(snap["as_of"]) <= datetime.now(timezone.utc)
    finally:
        committee._PROSPECTIVE_DAY.reset(token)


def test_macro_backtest_keeps_stale_and_missing_rows_unavailable(seeded_tmp_store):
    from openinvest.capabilities import tools

    with _patch_tools_to_date("2021-04-30"):
        snap = tools._impl_get_macro_snapshot()
        assert snap["observations"]["vix"]["last_bar"].startswith("2020-02-13")
        assert not snap["observations"]["vix"]["available"]
        assert snap["vix"] is None


def test_macro_tool_clock_cannot_be_supplied_by_caller(seeded_tmp_store):
    import json
    from openinvest.capabilities import tools

    with _patch_tools_to_date(CUT):
        result = json.loads(tools.execute_tool_call("get_macro_snapshot", {"now": "2030-01-01"}))
        assert "error" in result
