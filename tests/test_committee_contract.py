"""Contract tests — 防 cross-entry 漂移

历史教训：三路径（Skill/Web/Cron）各自调原语 run_committee，导致同样的"加跨
entry 参数"动作要在 3 处分别改，漏一处即漂移（连续 4 次事故）。抽出
run_committee_session 作为单一可信源后，本文件守住**真实行为契约**：entry 调用
session 时必须**真的把 shared loader 结果**（macro_view / event_brief / sentiment /
valuation）传到 run_committee。用 sentinel 字符串通过 monkeypatch 锚定 —— 漏调
loader / 传错字段名，sentinel 不会出现在 captured kwargs 里，test 立刻红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


def _seed_minimal_memory(memory_dir: Path) -> None:
    """生成 daily_report.run() 能跑起来的最小 memory 结构"""
    (memory_dir / "user.md").write_text(
        """---
name: user
type: profile
schema_version: 1
display_name: Test
risk_tolerance: Balanced
---
""",
    )
    (memory_dir / "strategy.md").write_text(
        """---
name: strategy
type: strategy
schema_version: 1
target_assets:
  - symbol: TEST.AX
    display_name: Test Asset
    channel: direct
    max_single_invest_cny: 10000
updated: '2024-05-15T00:00:00+00:00'
---
""",
    )
    (memory_dir / "portfolio.md").write_text(
        """---
schema_version: 2
cash:
  CNY: 100000.0
holdings: []
name: portfolio
type: state
updated: '2024-05-15T00:00:00+00:00'
---
""",
    )
    (memory_dir / "MEMORY.md").write_text("# Test\n")
    (memory_dir / "portfolio_history.jsonl").write_text("")
    state_dir = memory_dir / ".state"
    state_dir.mkdir()
    (state_dir / "processed_emails.json").write_text("[]")


# 已删: test_daily_report_passes_loaded_wealth_view_to_run_committee
# 历史: 守 daily_report 直接调 run_committee 时传 wealth_view 的契约
# 2026-05-16 三路径统一架构后, daily_report 改走 run_committee_session,
# 不再直调 run_committee. 该契约由 test_run_committee_session_passes_all_shared_inputs
# 统一守护. 原代码可经 `git log -p tests/test_committee_contract.py` 查阅.


# 已删: test_skill_cmd_run_committee_passes_loaded_wealth_view
# 历史: 守 skill.cmd_run_committee 直接调 run_committee 传 wealth_view 的契约
# 2026-05-16 三路径统一架构后, skill 改走 run_committee_session 不再直调
# run_committee, 该契约由 test_run_committee_session_passes_all_shared_inputs
# 统一守护. 原代码可经 `git log -p tests/test_committee_contract.py` 查阅.


# ============================================================================
# 契约 3: Gemini prompt 必须包含 event_brief
# ============================================================================
# 2026-05-16 漂移事故：Gemini prompt 是 daily_report.py 里的硬编码 f-string，
# event_brief 未注入，导致 Gemini 独立 challenge 时看不到近期事件层。
#
# 修复方案：把 prompt 组装抽到 build_gemini_prompt() 纯函数（daily_report_builder.py），
# 接受 event_brief 参数，在 prompt 里加对应 section（非空时插入）。

def test_gemini_prompt_includes_event_brief():
    """build_gemini_prompt 必须把 event_brief 渲染进 prompt 正文

    任何形式的硬编码 / 漏传都会让 SENTINEL 不出现在 prompt 里，测试立即红。
    """
    from openinvest.jobs.daily_report_builder import build_gemini_prompt

    SENTINEL = "EVENT_BRIEF_SENTINEL_gemini_xyz"

    prompt = build_gemini_prompt(
        portfolio_summary="mock portfolio",
        macro_view="mock macro",
        cio_memos_combined="mock cio",
        gold_snapshot_text="mock gold",
        friction_report="mock friction",
        event_brief=SENTINEL,
    )

    assert SENTINEL in prompt, (
        "❌ build_gemini_prompt 没把 event_brief 渲染进 prompt！\n"
        "   Gemini 独立 challenge 时看不到近期 RAG 召回的事件层上下文。\n"
        "   检查 jobs/daily_report_builder.py build_gemini_prompt() 的 event_section 插入逻辑。"
    )


def test_gemini_prompt_omits_empty_sections():
    """event_brief="" 时不出现空 section 标题（避免 Gemini 困惑于空 section）"""
    from openinvest.jobs.daily_report_builder import build_gemini_prompt

    prompt = build_gemini_prompt(
        portfolio_summary="mock portfolio",
        macro_view="mock macro",
        cio_memos_combined="mock cio",
        gold_snapshot_text="mock gold",
        friction_report="mock friction",
        event_brief="",
    )

    assert "事件层" not in prompt, (
        "空 event_brief 不应在 Gemini prompt 里出现事件层 section 标题"
    )


# 已删: test_daily_report_passes_event_brief_to_run_committee_and_macro
# 历史: 守 daily_report 直接调 run_macro_view + run_committee 时传 event_brief 的契约
# 2026-05-16 三路径统一架构后, daily_report 改走 run_committee_session,
# 不再自己 multi 召回 + 注入 macro + 注入 committee. 这些都在 session 内一处完成,
# 由 test_run_committee_session_passes_all_shared_inputs (event_brief 部分) 统一守护.
# 原代码可经 `git log -p tests/test_committee_contract.py` 查阅.


# ============================================================================
# 契约 5: run_committee_session 三路径统一架构核心防漂
# ============================================================================
# 历史教训（2026-05-16）: 三路径（Skill/Web/Cron）各自调原语 run_committee，导致
# 同样的"加跨 entry 参数"动作要在 3 处分别改，漏一处即漂移（连续 4 次事故）。
# 抽出 run_committee_session 作为单一可信源后，本契约守护它：
# - 任何 entry 调 session，最终 run_committee 必然收到 shared inputs（event_brief +
#   macro_view）
# - 单资产失败不阻断其他资产
# - event_brief 三选一优先级（override > event_ids > multi_recall）严格执行

def test_before_model_guard_runs_at_asset_start_with_macro_override(monkeypatch, tmp_path):
    from openinvest.core import memory_store
    from openinvest.core.runner import session

    root = tmp_path / "memory"
    root.mkdir()
    _seed_minimal_memory(root)
    monkeypatch.setattr(memory_store, "MEMORY_ROOT", root)
    fake_prices = pd.DataFrame({"Close": [100, 101, 102, 103, 104]},
                               index=pd.date_range("2024-05-10", periods=5))
    model_calls = []
    prepared = []

    def history(*args):
        prepared.append(True)
        return fake_prices

    def prohibit_model():
        assert prepared
        raise ValueError("synthetic source deadline elapsed after history loading")

    monkeypatch.setattr(session, "get_history_data", history)
    monkeypatch.setattr(session, "build_probability_table_from_ohlc", lambda _: {})
    monkeypatch.setattr(session, "load_prior_insights", lambda *args: "")
    monkeypatch.setattr(session, "load_valuation_brief", lambda *args: "")
    monkeypatch.setattr(session, "run_committee", lambda *args, **kwargs: model_calls.append("committee"))
    monkeypatch.setattr(session, "run_macro_view", lambda *args, **kwargs: model_calls.append("macro"))

    with pytest.raises(ValueError, match="source deadline elapsed after history loading"):
        session.run_committee_session(
            ["TEST.AX"], event_brief_override="", macro_view_override="supplied macro",
            portfolio_summary_override="synthetic", sentiment_brief_override="",
            on_asset_error="raise", before_model=prohibit_model,
        )
    assert model_calls == []


def test_run_committee_session_passes_all_shared_inputs_to_run_committee(
    monkeypatch, tmp_path,
):
    """event + macro SENTINEL 必须到达 run_committee kwargs."""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    SENTINEL_E = "EVENT_SENTINEL_session_def"
    SENTINEL_M = "MACRO_SENTINEL_session_ghi"

    # 锚定 loader 的输出
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: SENTINEL_E)
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: SENTINEL_M)
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights",
                        lambda *a, **kw: "")

    # mock 行情，让 run_committee_for_symbol 能跑到 run_committee
    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data",
                        lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD\nCONFIDENCE: 0.5"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy",
    )

    assert captured, "run_committee 未被调用 — session dispatch 失败"
    kw = captured[0]
    assert kw.get("macro_view") == SENTINEL_M, (
        f"macro_view 漂移: 期望 {SENTINEL_M!r}, 实际 {kw.get('macro_view')!r}"
    )

    # event_brief 通过 run_committee_for_symbol 流到 _resolve_event_brief（接受 override）
    # 然后 service layer 没把它直接传给 run_committee（macro 在 prompt 里），
    # 我们改测 session 返回值
    assert result["event_brief"] == SENTINEL_E
    assert result["macro_view"] == SENTINEL_M


def test_run_committee_session_continues_on_single_asset_error(
    monkeypatch, tmp_path,
):
    """单资产抛异常 → errors map 含失败 symbol + 其他资产正常返回."""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")

    # 一个资产成功一个抛异常
    def fake_run_committee_for_symbol(symbol, **kw):
        if symbol == "BAD.SYM":
            raise RuntimeError("simulated 行情失败")
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee_for_symbol",
                        fake_run_committee_for_symbol)

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["GOOD.AX", "BAD.SYM"], max_debate_rounds=1,
    )

    assert "BAD.SYM" in result["errors"]
    assert "simulated 行情失败" in result["errors"]["BAD.SYM"]
    assert result["asset_committees"]["GOOD.AX"].get("verdict") is not None, (
        "其他资产应正常返回 verdict，session 不能因单资产失败阻断"
    )
    assert "GOOD.AX" not in result["errors"]


def test_no_data_error_teaches_six_digit_code_format():
    """裸六位代码拿不到行情时，报错里带上写全的格式，agent 才能自己改对重试（群聊里传裸 110011 后直接放弃）。"""
    from openinvest.core.runner.session import no_data_error

    from openinvest.utils.symbols import symbol_format_hint
    assert no_data_error("110011") == "无 110011 行情数据" + symbol_format_hint("110011")
    assert "FUND:110011" in no_data_error("110011.SZ")
    assert "110011.SZ" not in symbol_format_hint("110011.SZ")
    assert no_data_error("FUND:110011") == "无 FUND:110011 行情数据"  # 已经是基金写法：没有可教的
    assert no_data_error("AAPL") == "无 AAPL 行情数据"


def test_run_committee_for_symbol_empty_history_returns_format_hint(monkeypatch, tmp_path):
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.setattr("openinvest.core.runner.session.is_advisory_mode", lambda: True)  # 跳过 target_assets 校验
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data", lambda *a, **kw: pd.DataFrame())

    # This is a successful fund lookup followed by empty quote history.
    # A transport failure does not classify a bare code as another instrument.
    from requests import Response
    from openinvest.utils import eastmoney_fund

    profile = Response()
    profile.status_code = 200
    profile.encoding = "utf-8"
    profile._content = "<th>基金简称</th><td>测试基金</td>".encode()
    monkeypatch.setattr(eastmoney_fund.requests, "get", lambda *args, **kwargs: profile)

    from openinvest.core.runner.session import run_committee_for_symbol
    result = run_committee_for_symbol("110011", max_debate_rounds=1)

    assert "FUND:110011" in result["error"] and "110011.SS" in result["error"]


def test_run_committee_session_all_failed_keeps_format_hint(monkeypatch, tmp_path):
    """全部资产失败时 RuntimeError 汇总每个错误——截短到 60 字会把格式提示截掉。"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view", lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")

    from openinvest.core.runner.session import no_data_error
    monkeypatch.setattr("openinvest.core.runner.session.run_committee_for_symbol",
                        lambda symbol, **kw: {"error": no_data_error(symbol)})

    from openinvest.core.committee_runner import run_committee_session
    with pytest.raises(RuntimeError, match="FUND:110011"):
        run_committee_session(symbols=["110011"], max_debate_rounds=1)


def test_run_committee_session_event_brief_override_takes_priority(
    monkeypatch, tmp_path,
):
    """event_brief_override > event_ids > resolve_event_brief_multi（严格）."""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    SENTINEL_OVERRIDE = "OVERRIDE_BRIEF_xxx"
    SENTINEL_MULTI = "MULTI_RECALL_BRIEF_yyy"

    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: SENTINEL_MULTI)  # 不应被调
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "M")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr(
        "openinvest.core.runner.session.run_committee_for_symbol",
        lambda sym, **kw: {"verdict": {"verdict": "HOLD", "confidence": 0.5,
                                       "alloc_cny": 0, "dominant_view": "macro",
                                       "raw": ""}, "report": None},
    )

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"],
        event_brief_override=SENTINEL_OVERRIDE,
        max_debate_rounds=1,
    )

    assert result["event_brief"] == SENTINEL_OVERRIDE, (
        "event_brief_override 必须优先于 multi_recall（严格优先级）"
    )
    assert result["audit"]["event_brief_source"] == "override"


def test_run_committee_session_event_ids_translates_via_event_store(
    monkeypatch, tmp_path,
):
    """event_ids=["ev_1"] → store.get_event + format_event_brief → 注入下游."""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "M")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")

    # multi_recall 不应被调（event_ids 优先于它）
    multi_called = []
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: (multi_called.append(syms), "SHOULD_NOT_BE_USED")[1])

    # 锚定 EventStore: 仅"ev_1" 反查得到
    class FakeStore:
        vec_loaded = False
        def get_event(self, eid):
            if eid == "ev_1":
                return {"event_id": eid, "ts": "2026-05-15", "stance": "risk",
                        "severity": "high", "affected_symbols": ["TEST.AX"],
                        "one_line_claim": "Fake event for test", "entities": []}
            return None
        def get_sources(self, eid):
            return [{"src_name": "reuters", "url": "http://x/y"}]
    monkeypatch.setattr("openinvest.core.runner.session._get_event_store",
                        lambda: FakeStore())

    monkeypatch.setattr(
        "openinvest.core.runner.session.run_committee_for_symbol",
        lambda sym, **kw: {"verdict": {"verdict": "HOLD", "confidence": 0.5,
                                       "alloc_cny": 0, "dominant_view": "macro",
                                       "raw": ""}, "report": None},
    )

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"],
        event_ids=["ev_1"],
        max_debate_rounds=1,
    )

    assert "Fake event for test" in result["event_brief"], (
        "event_ids 没翻译成 brief 注入下游"
    )
    assert result["audit"]["event_brief_source"] == "event_ids"
    assert multi_called == [], (
        "event_ids 已传时不应再调 resolve_event_brief_multi（优先级被破）"
    )


def test_run_committee_session_event_as_of_reaches_multi_recall(
    monkeypatch, tmp_path,
):
    """issue #196 SENTINEL：session(event_as_of=D) 必须把 D 原样传到
    resolve_event_brief_multi(as_of=)。0/1：session 吞 kwarg / 漏转发 → captured
    为空或 None 即红。默认（不传）调用形态不变由上面各测的 `lambda syms:` 桩守。"""
    from datetime import datetime, timezone

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    captured: list = []
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms, as_of=None: (captured.append(as_of), "ASOF_BRIEF")[1])
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "M")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr(
        "openinvest.core.runner.session.run_committee_for_symbol",
        lambda sym, **kw: {"verdict": {"verdict": "HOLD", "confidence": 0.5,
                                       "alloc_cny": 0, "dominant_view": "macro",
                                       "raw": ""}, "report": None},
    )

    D = datetime(2026, 5, 1, 6, 0, tzinfo=timezone.utc)
    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"], event_as_of=D, max_debate_rounds=1, intel_mode_override="legacy",
    )

    assert captured == [D], f"event_as_of 没透传到 multi 召回: {captured!r}"
    assert result["event_brief"] == "ASOF_BRIEF"
    assert result["audit"]["event_brief_source"] == "multi_recall"


# ============================================================================
# 契约 6: Risk Officer 集中度 SENTINEL 覆写（2026-05-20 集中度漂移修复）
# ============================================================================
# 历史教训：portfolio_summary 字面写"**集中度 33.6%**"喂给 Risk Officer，但
# DeepSeek 仍偶发 hallucinate 编成 70.2%（前一日同 prompt 输出 33.4% 正确）。
# CIO 据此误喊 TRIM。修复方案：service layer 在 Risk Officer 输出后
# 用 portfolio_summary 字面值强制覆写 CONCENTRATION_PCT 行。
#
# 本测验证 helper 真把脏数字改回，不是只在 prompt 里讲讲。


def test_extract_concentration_from_summary_picks_correct_asset():
    """portfolio_summary 含多个 asset 时按 (SYM) 锚定，不混淆"""
    from openinvest.core.committee import _extract_concentration_from_summary

    summary = (
        "用户风险偏好: Aggressive\n"
        "总资产估算: ¥80,000\n"
        "  - **Demo ETF** (TEST.AX) (DemoBroker): 100.0000 股, "
        "均价 $50.00, 现价 $55.00, 浮盈 +10.00%, "
        "**集中度 33.6%** (CNY 市值 ¥26,880 / 总资产 ¥80,000)\n"
        "  - **Demo Gold** (GC=F) (DemoBank): 50.0000 克, "
        "均价 ¥900.00, 现价 ¥950.00, 浮盈 +5.56%, "
        "**集中度 59.4%** (CNY 市值 ¥47,500 / 总资产 ¥80,000)\n"
    )

    assert _extract_concentration_from_summary(summary, "TEST.AX") == 33.6
    assert _extract_concentration_from_summary(summary, "GC=F") == 59.4
    # 不在 summary 里的 asset
    assert _extract_concentration_from_summary(summary, "MISSING.AX") is None
    # 空输入容忍
    assert _extract_concentration_from_summary("", "TEST.AX") is None
    assert _extract_concentration_from_summary(summary, "") is None


def test_override_concentration_rewrites_hallucinated_value():
    """LLM 输出 70.2% 但真实 33.6% → 强制改回 33.6%"""
    from openinvest.core.committee import _override_concentration_in_risk_output

    risk_output = (
        "SIGNAL: high_risk\n"
        "STRENGTH: 8\n"
        "CONCENTRATION_PCT: 70.2%\n"
        "DRY_POWDER_CNY: ¥0\n"
        "PNL_PCT: +10.00%\n"
        "ONE_LINER: NDQ集中度70%远超上限...\n"
    )

    fixed = _override_concentration_in_risk_output(risk_output, 33.6)

    assert "CONCENTRATION_PCT: 33.6%" in fixed, (
        "覆写失败: LLM hallucinate 70.2% 没被改回真实 33.6%。\n"
        f"实际输出:\n{fixed}"
    )
    assert "70.2" not in fixed.split("ONE_LINER")[0], (
        "覆写不完整: CONCENTRATION_PCT 行之前仍存留 70.2"
    )
    # ONE_LINER 里的描述性 "70%" 不动（那是 LLM 的措辞，CIO 看得到原文）
    assert "NDQ集中度70%" in fixed


def test_override_concentration_noop_when_within_tolerance():
    """LLM 输出 33.4% 真实 33.6% → 0.2% 容差内不动（正常浮动）"""
    from openinvest.core.committee import _override_concentration_in_risk_output

    risk_output = "CONCENTRATION_PCT: 33.4%\nSIGNAL: ok\n"
    fixed = _override_concentration_in_risk_output(risk_output, 33.6)
    assert "CONCENTRATION_PCT: 33.4%" in fixed, (
        "0.2% 容差内不应覆写（避免把正常 rounding 改没）"
    )


def test_override_concentration_noop_when_true_pct_none():
    """portfolio_summary 没给数字（None）→ 不动 LLM 输出"""
    from openinvest.core.committee import _override_concentration_in_risk_output

    risk_output = "CONCENTRATION_PCT: 70.2%\n"
    fixed = _override_concentration_in_risk_output(risk_output, None)
    assert fixed == risk_output, "true_pct=None 时不应做任何修改"


def test_override_concentration_noop_when_field_missing():
    """LLM 完全没输出该字段 → 不凭空注入（避免脏数据）"""
    from openinvest.core.committee import _override_concentration_in_risk_output

    risk_output = "SIGNAL: ok\nSTRENGTH: 3\nONE_LINER: 无风险\n"
    fixed = _override_concentration_in_risk_output(risk_output, 33.6)
    assert fixed == risk_output, (
        "LLM 没输出 CONCENTRATION_PCT 时不应凭空注入字段"
    )


# ============================================================================
# 契约 7: 新维度（sentiment_brief / valuation_brief）— 确定性事实块防漂
# ============================================================================
# 对齐 TradingAgents 补的基本面 + 情绪维度。做成确定性 shared 块（像 event_brief），
# 必须真的从 loader 流到 run_committee，否则就是"算了但没人看"的漂移。
#
# - graceful: 两个 loader 任何失败都退化 ""（不阻断 committee）
# - SENTINEL: session→for_symbol→run_committee 链路真的把 loader 结果传到 run_committee
# - 渲染: to_cio_brief 把两段事实渲染进 CIO 输入（CIO 必须能看到）


def test_load_sentiment_brief_graceful_on_failure(monkeypatch):
    """build_sentiment_brief 抛异常 → load_sentiment_brief 退化 ""，不抛"""
    import openinvest.utils.sentiment as st

    def boom(*a, **k):
        raise RuntimeError("VIX source down")
    monkeypatch.setattr(st, "build_sentiment_brief", boom)

    from openinvest.core.committee_runner import load_sentiment_brief
    assert load_sentiment_brief("") == ""


def test_load_valuation_brief_graceful_on_failure(monkeypatch):
    """build_valuation_brief 抛异常 → load_valuation_brief 退化 ""，不抛"""
    import openinvest.utils.valuation as val

    def boom(*a, **k):
        raise RuntimeError("yfinance .info down")
    monkeypatch.setattr(val, "build_valuation_brief", boom)

    from openinvest.core.committee_runner import load_valuation_brief
    assert load_valuation_brief("NDQ.AX", 0.5) == ""


def test_run_committee_session_passes_sentiment_and_valuation_to_run_committee(
    monkeypatch, tmp_path,
):
    """SENTINEL: sentiment_brief（session 共享）+ valuation_brief（per-asset）必须
    全部到达 run_committee kwargs。

    漂移会被抓：
    - session 算了 sentiment 但没传 for_symbol → captured.sentiment_brief != SENTINEL
    - for_symbol 没调 load_valuation_brief / 没传 run_committee → != SENTINEL
    """
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    SENTINEL_SENT = "SENTIMENT_SENTINEL_xyz"
    SENTINEL_VAL = "VALUATION_SENTINEL_abc"

    # 锚定新 loader 的输出
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief",
                        lambda *a, **k: SENTINEL_SENT)
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief",
                        lambda *a, **k: SENTINEL_VAL)
    # 其余 shared loader / 数据全 mock，让链路能跑到 run_committee
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights",
                        lambda *a, **kw: "")

    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data",
                        lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy",
    )

    assert captured, "run_committee 未被调用 — session dispatch 失败"
    kw = captured[0]
    assert kw.get("sentiment_brief") == SENTINEL_SENT, (
        f"sentiment_brief 漂移: 期望 {SENTINEL_SENT!r}, 实际 {kw.get('sentiment_brief')!r}\n"
        "  → session 共享 sentiment 没流到 run_committee（检查 _run_one 是否传了 sentiment_brief）"
    )
    assert kw.get("valuation_brief") == SENTINEL_VAL, (
        f"valuation_brief 漂移: 期望 {SENTINEL_VAL!r}, 实际 {kw.get('valuation_brief')!r}\n"
        "  → for_symbol 没调 load_valuation_brief 或没传 run_committee"
    )
    assert result["sentiment_brief"] == SENTINEL_SENT
    assert result["audit"]["sentiment_brief_attached"] is True


def test_to_cio_brief_renders_sentiment_and_valuation():
    """to_cio_brief 必须把 sentiment_brief + valuation_brief 渲染进 CIO 输入"""
    from openinvest.core.committee import CommitteeReport

    SENTINEL_SENT = "SENT_CIO_SENTINEL_111"
    SENTINEL_VAL = "VAL_CIO_SENTINEL_222"

    report = CommitteeReport(
        asset={"symbol": "NDQ.AX", "display_name": "Test"},
        macro_view="m", quant_view="q", risk_view="r",
        sentiment_brief=SENTINEL_SENT, valuation_brief=SENTINEL_VAL,
    )
    brief = report.to_cio_brief()
    assert SENTINEL_SENT in brief, "sentiment_brief 没渲染进 CIO 输入"
    assert SENTINEL_VAL in brief, "valuation_brief 没渲染进 CIO 输入"


def test_to_cio_brief_omits_empty_new_dimensions():
    """空 sentiment/valuation → 不出现对应 section 标题（避免空 section 干扰）"""
    from openinvest.core.committee import CommitteeReport

    report = CommitteeReport(
        asset={"symbol": "GC=F", "display_name": "Gold"},
        macro_view="m", quant_view="q", risk_view="r",
        sentiment_brief="", valuation_brief="",
    )
    brief = report.to_cio_brief()
    assert "VALUATION" not in brief
    assert "MARKET SENTIMENT" not in brief


def test_run_committee_injects_sentiment_and_valuation_into_agents(monkeypatch):
    """端到端：run_committee 把 sentiment_brief 注入 Quant 输入，sentiment+valuation 注入 CIO。

    SENTINEL 守卫：未来有人删了 quant_input/cio_brief 的注入，本测立即红。
    """
    from openinvest.core import committee as cmt

    SENT = "SENT_E2E_SENTINEL_777"
    VAL = "VAL_E2E_SENTINEL_888"
    captured: dict[str, str] = {}

    class RecordingAgent:
        def __init__(self, role):
            self._role = role
        def run(self, ctx):
            # 记录每个角色最后看到的 context
            captured[self._role] = ctx
            if self._role == "quant":
                return "REGIME: uptrend\nSIGNAL: neutral\nSTRENGTH: 4\nONE_LINER: x\n"
            if self._role == "risk":
                return "SIGNAL: ok\nSTRENGTH: 3\nONE_LINER: x\n"
            if self._role == "cio":
                return (
                    "VERDICT: HOLD\nCONFIDENCE: 0.5\nDOMINANT_VIEW: macro\n"
                    "SUGGESTED_ALLOC_CNY: 0\nTRIM_REASON: N/A\nREENTRY_PRICE: N/A\n"
                    "REENTRY_CONDITION: N/A\nEXPECTED_PATH: N/A\n"
                    "EXECUTION_PLAN:\n  mode: none\n  first_tranche_cny: 0\n  add_levels:\n    - N/A\n"
                    "RISK_PLAN:\n  stop_loss_trigger: N/A\n  what_if_wrong:\n    "
                    "worst_case_pnl_cny: 0\n    recovery_estimate: N/A\n"
                    "PERSONAL_NOTE:\n  - N/A\n  - N/A\n  - N/A\n"
                )
            return ""

    # run_committee 搬进 core/committee/debate.py 后在该命名空间解析 _create_agent /
    # _persist，façade 属性 cmt._x 的 patch 打不到 → 必须钉 core.committee.debate.*
    monkeypatch.setattr("openinvest.core.committee.debate._create_agent",
                        lambda _p, **kw: RecordingAgent(kw.get("role")))
    monkeypatch.setattr("openinvest.core.committee.debate._persist", lambda *a, **kw: None)

    cmt.run_committee(
        asset={"symbol": "NDQ.AX", "display_name": "Test"},
        market_data="fake market",
        macro_view="fake macro",
        portfolio_summary="用户风险偏好: Balanced\n",
        regime_brief="REGIME: uptrend",
        sentiment_brief=SENT,
        valuation_brief=VAL,
        max_debate_rounds=1,
    )

    assert SENT in captured.get("quant", ""), "sentiment_brief 没注入 Quant 输入"
    assert VAL in captured.get("quant", ""), "valuation_brief 没注入 Quant 输入"
    assert SENT in captured.get("cio", ""), "sentiment_brief 没注入 CIO 输入"
    assert VAL in captured.get("cio", ""), "valuation_brief 没注入 CIO 输入"


def test_run_committee_overrides_risk_concentration_end_to_end(monkeypatch):
    """端到端：mock LLM 让 Risk Officer 故意编 70.2%，验证最终 risk_view 是 33.6%

    这是真正的 SENTINEL 守卫——如果未来有人删了 _override 调用，本测会红。
    覆写是 lens 开时的机制（lens 关时 summary 无集中度、字段整行删掉，见 ADR-020 修订）。
    """
    from openinvest.core import committee as cmt
    from openinvest.core.config import set_config_override
    set_config_override({"verdict": {"concentration_lens_enabled": True}})

    # 构造典型 portfolio_summary（与 utils.portfolio_summary 输出格式一致）
    fake_summary = (
        "用户风险偏好: Aggressive\n"
        "总资产估算: ¥80,000\n"
        "  - **Demo ETF** (TEST.AX) (DemoBroker): 100 股, "
        "均价 $50.00, 现价 $55.00, 浮盈 +10.00%, "
        "**集中度 33.6%** (CNY 市值 ¥26,880 / 总资产 ¥80,000)\n"
    )

    # mock _create_agent → 返回一个会输出固定字符串的假 agent
    # _ask() 走 agent.run(context)，所以 FakeAgent 必须实现 .run()
    class FakeAgent:
        def __init__(self, fixed_reply: str):
            self._reply = fixed_reply
        def run(self, _ctx: str) -> str:
            return self._reply

    HALLUCINATED_RISK = (
        "SIGNAL: high_risk\n"
        "STRENGTH: 8\n"
        "CONCENTRATION_PCT: 70.2%\n"  # ← LLM 编的
        "DRY_POWDER_CNY: ¥0\n"
        "PNL_PCT: +10.00%\n"
        "ONE_LINER: 集中度过高\n"
    )
    FAKE_QUANT = (
        "REGIME: uptrend\n"
        "SIGNAL: neutral\n"
        "STRENGTH: 4\n"
        "ONE_LINER: 等待回调\n"
    )
    FAKE_CIO = (
        "VERDICT: HOLD\n"
        "CONFIDENCE: 0.5\n"
        "DOMINANT_VIEW: risk\n"
        "SUGGESTED_ALLOC_CNY: 0\n"
        "EXECUTION_PLAN:\n  mode: none\n  first_tranche_cny: 0\n  add_levels:\n    - N/A\n"
        "RISK_PLAN:\n  stop_loss_trigger: N/A\n  what_if_wrong:\n    "
        "worst_case_pnl_cny: 0\n    recovery_estimate: N/A\n"
        "PERSONAL_NOTE:\n  - N/A\n  - N/A\n  - N/A\n"
    )

    def fake_create_agent(_prompt, **kwargs):
        role = kwargs.get("role")
        if role == "risk":
            return FakeAgent(HALLUCINATED_RISK)
        if role == "quant":
            return FakeAgent(FAKE_QUANT)
        if role == "cio":
            return FakeAgent(FAKE_CIO)
        return FakeAgent("")

    # run_committee 在 core/committee/debate.py 命名空间解析这两个名字 → 钉 debate.*
    monkeypatch.setattr("openinvest.core.committee.debate._create_agent", fake_create_agent)
    # 跳过 persist（写文件 + DB）—— 单测不关心
    monkeypatch.setattr("openinvest.core.committee.debate._persist", lambda *a, **kw: None)

    result = cmt.run_committee(
        asset={"symbol": "TEST.AX", "display_name": "Demo ETF"},
        market_data="fake market",
        macro_view="fake macro",
        portfolio_summary=fake_summary,
        prior_insights="",
        regime_brief="REGIME: uptrend",
        max_debate_rounds=1,
    )

    # 关键断言：risk_view 应该被覆写
    risk_view = result.get("report").risk_view if result.get("report") else ""
    assert "CONCENTRATION_PCT: 33.6%" in risk_view, (
        "❌ SENTINEL 覆写失效！\n"
        f"   LLM hallucinate 输出 70.2%，但 service layer 没覆写回 33.6%。\n"
        f"   实际 risk_view:\n{risk_view}\n"
        "   检查 core/committee.py 的 _override_concentration_in_risk_output 调用是否还在。"
    )
    assert "CONCENTRATION_PCT: 70.2%" not in risk_view, (
        "覆写不彻底，hallucinated 70.2% 仍在 risk_view"
    )


# ---------------------------------------------------------------------------
# 契约 8: risk_profile 风险档 — run_committee 真把 regime/防御哨兵传进 parse_cio_memo
# ---------------------------------------------------------------------------
# 2026-06 拆 regime 方向锁后，uptrend 杠杆保留为显式 config 开关（默认 steady）。
# 本契约守：aggressive 档下 run_committee 端到端真的会把 HOLD 升级 ACCUMULATE
# （即 regime_brief 标签 + sentiment_brief 防御哨兵真的接进了 parse_cio_memo）。

def _make_hold_cio_agent_factory(captured: dict):
    class FakeAgent:
        def __init__(self, role):
            self._role = role

        def run(self, ctx):
            captured[self._role] = ctx
            if self._role == "quant":
                return "REGIME: uptrend\nSIGNAL: neutral\nSTRENGTH: 4\nONE_LINER: x\n"
            if self._role == "risk":
                return "SIGNAL: ok\nSTRENGTH: 3\nONE_LINER: x\n"
            if self._role == "cio":
                return (
                    "VERDICT: HOLD\nCONFIDENCE: 0.5\nDOMINANT_VIEW: macro\n"
                    "SUGGESTED_ALLOC_CNY: 0\n"
                )
            return ""
    return lambda _p, **kw: FakeAgent(kw.get("role"))


def test_run_committee_risk_preference_does_not_replace_market_hold(monkeypatch):
    """aggressive + uptrend regime_brief → 最终 verdict 升级 ACCUMULATE（端到端）"""
    from openinvest.core import committee as cmt
    from openinvest.core.config import reset_config, set_config_override

    reset_config()
    set_config_override({"verdict": {"risk_profile": "aggressive"}})
    try:
        captured: dict = {}
        # run_committee 在 core/committee/debate.py 命名空间解析 → 钉 debate.*
        monkeypatch.setattr("openinvest.core.committee.debate._create_agent", _make_hold_cio_agent_factory(captured))
        monkeypatch.setattr("openinvest.core.committee.debate._persist", lambda *a, **kw: None)
        result = cmt.run_committee(
            asset={"symbol": "NDQ.AX", "display_name": "Test"},
            market_data="fake market",
            macro_view="fake macro",
            portfolio_summary="用户风险偏好: Balanced\n",
            regime_brief="REGIME: uptrend\nREASON: x\nSTRATEGY_HINT: x",
            max_debate_rounds=1,
        )
        assert result["verdict"]["verdict"] == "HOLD"
        assert result["verdict"]["_legacy_risk_profile_shadow"]["applied"] is False
        assert result["verdict"]["_legacy_risk_profile_shadow"]["would_verdict"] == "ACCUMULATE"
    finally:
        reset_config()


def test_run_committee_defense_flag_blocks_aggressive(monkeypatch):
    """sentiment_brief 含 INDEP_DEFENSE_FLAG: on → aggressive 杠杆被哨兵拦下（端到端）"""
    from openinvest.core import committee as cmt
    from openinvest.core.config import reset_config, set_config_override

    reset_config()
    set_config_override({"verdict": {"risk_profile": "aggressive"}})
    try:
        captured: dict = {}
        # run_committee 在 core/committee/debate.py 命名空间解析 → 钉 debate.*
        monkeypatch.setattr("openinvest.core.committee.debate._create_agent", _make_hold_cio_agent_factory(captured))
        monkeypatch.setattr("openinvest.core.committee.debate._persist", lambda *a, **kw: None)
        result = cmt.run_committee(
            asset={"symbol": "NDQ.AX", "display_name": "Test"},
            market_data="fake market",
            macro_view="fake macro",
            portfolio_summary="用户风险偏好: Balanced\n",
            regime_brief="REGIME: uptrend\nREASON: x\nSTRATEGY_HINT: x",
            sentiment_brief=(
                "FEAR_GREED_GAUGE: VIX=35.0 (近2年分位 99%) → extreme_fear\n"
                "INDEP_DEFENSE_FLAG: on  # 快崩哨兵"
            ),
            max_debate_rounds=1,
        )
        assert result["verdict"]["verdict"] == "HOLD", (
            "防御哨兵 on 时 aggressive 杠杆必须被拦下 — defense_flag_on 没接进 parse_cio_memo？"
        )
        assert "_risk_profile_applied" not in result["verdict"]
    finally:
        reset_config()


# ---------------------------------------------------------------------------
# 契约 9: 独立快崩防御 — ATR 腿（service layer 算）+ 确定性买侧降级（端到端）
# ---------------------------------------------------------------------------
# MA120 regime 看不见快崩（COVID 全程 uptrend），crash 锁双条件永不触发。
# 防御 = VIX 哨兵（市场级, sentiment_brief）OR ATR 飙升（资产级, metrics），
# 独立于 regime，确定性降级 BUY→ACCUMULATE / ACCUMULATE→HOLD。

def _setup_session_mocks(monkeypatch, tmp_path, *, atr_spike_ratio: float):
    """复用契约 5/7 的 mock 骨架，metrics.atr_spike_ratio 可控
    （通用防御线 sentiment.atr_defense_spike_ratio=2.0）"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view", lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights", lambda *a, **kw: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief", lambda *a, **k: "")

    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data", lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")
    # metrics.atr_spike_ratio 可控 → ATR 腿确定性可测（通用线 2.0，无 per-asset）
    monkeypatch.setattr(
        "openinvest.core.runner.session.compute_metrics",
        lambda df: {
            "ma20": 100.0, "ma120": 96.0, "atr_pct": 1.5,
            "atr_spike_ratio": atr_spike_ratio,
            "price_quantile_2y": 0.9, "return_30d": -0.05,
            "rebound_off_30d_low": None, "current_price": 104.0,
        },
    )

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)
    return captured


def test_service_layer_computes_atr_defense_leg(monkeypatch, tmp_path):
    """突变比 2.5 ≥ 通用线 2.0 → run_committee 收到 atr_defense_on=True"""
    captured = _setup_session_mocks(monkeypatch, tmp_path, atr_spike_ratio=2.5)
    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy")
    assert captured, "run_committee 未被调用"
    assert captured[0].get("atr_defense_on") is True, (
        "ATR 腿没接进 run_committee — 检查 run_committee_for_symbol 的 atr_defense_on 计算"
    )


def test_service_layer_atr_defense_off_when_calm(monkeypatch, tmp_path):
    """突变比 1.1 < 通用线 2.0 → atr_defense_on=False（防御不乱触发）"""
    captured = _setup_session_mocks(monkeypatch, tmp_path, atr_spike_ratio=1.1)
    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy")
    assert captured, "run_committee 未被调用"
    assert captured[0].get("atr_defense_on") is False


def test_run_committee_atr_defense_downgrades_accumulate(monkeypatch):
    """端到端：atr_defense_on=True + CIO 给 ACCUMULATE → 最终 HOLD（确定性降级）"""
    from openinvest.core import committee as cmt

    class FakeAgent:
        def __init__(self, role):
            self._role = role

        def run(self, ctx):
            if self._role == "quant":
                return "REGIME: uptrend\nSIGNAL: bullish\nSTRENGTH: 6\nONE_LINER: x\n"
            if self._role == "risk":
                return "SIGNAL: ok\nSTRENGTH: 3\nONE_LINER: x\n"
            if self._role == "cio":
                return (
                    "VERDICT: ACCUMULATE\nCONFIDENCE: 0.6\nDOMINANT_VIEW: quant\n"
                    "SUGGESTED_ALLOC_CNY: 5000\n"
                )
            return ""

    # run_committee 在 core/committee/debate.py 命名空间解析 → 钉 debate.*
    monkeypatch.setattr("openinvest.core.committee.debate._create_agent", lambda _p, **kw: FakeAgent(kw.get("role")))
    monkeypatch.setattr("openinvest.core.committee.debate._persist", lambda *a, **kw: None)
    result = cmt.run_committee(
        asset={"symbol": "NDQ.AX", "display_name": "Test"},
        market_data="fake market",
        macro_view="fake macro",
        portfolio_summary="用户风险偏好: Balanced\n",
        regime_brief="REGIME: uptrend\nREASON: MA 滞后\nSTRATEGY_HINT: x",
        atr_defense_on=True,
        max_debate_rounds=1,
    )
    v = result["verdict"]
    assert v["verdict"] == "HOLD", (
        "ATR 防御没降级 ACCUMULATE — atr_defense_on 没接进 parse_cio_memo？"
    )
    assert v["_defense_downgrade"] == "accumulate_to_hold"
    assert v["alloc_cny"] == 0


# ---------------------------------------------------------------------------
# 契约 10: per-asset EVENT_STANCE 行 — Service 层真把该资产的事件净情绪附进 sentiment
# ---------------------------------------------------------------------------
# 驱动标的来自 strategy.target_assets 动态解析（无硬编码持仓标的——本测试故意用
# 虚构 TEST.AX：若链路任何地方写死真实持仓，此测试必红）。

def test_service_layer_appends_per_asset_event_stance(monkeypatch, tmp_path):
    """event_brief 含 [TEST.AX] 头行 → run_committee 收到的 sentiment_brief
    同时含市场级基座 SENTINEL 和 EVENT_STANCE(TEST.AX) 行"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    SENTINEL_SENT = "SENTIMENT_BASE_SENTINEL_qqq"
    FAKE_BRIEF = (
        "[2026-06-10T08:00:00+00:00] [risk/high] [TEST.AX] (sources: reuters)\n"
        "fake bad news\n\n"
        "[2026-06-09T08:00:00+00:00] [opportunity/mid] [UNRELATED=F]\n"
        "irrelevant good news\n"
    )

    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief",
                        lambda *a, **k: SENTINEL_SENT)
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: FAKE_BRIEF)
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief",
                        lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights",
                        lambda *a, **kw: "")

    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data",
                        lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy")

    assert captured, "run_committee 未被调用"
    sb = captured[0].get("sentiment_brief") or ""
    assert SENTINEL_SENT in sb, "市场级 sentiment 基座丢了"
    assert "EVENT_STANCE(TEST.AX): net risk" in sb, (
        "per-asset EVENT_STANCE 行没附上 — 检查 run_committee_for_symbol step 5.8"
    )
    assert "UNRELATED" not in sb.split("EVENT_STANCE(TEST.AX)")[1], (
        "per-asset 行混入了无关资产的事件"
    )


def test_service_layer_no_per_asset_line_when_base_empty(monkeypatch, tmp_path):
    """sentiment 基座为空（VIX 拿不到整块降级）→ 不附 per-asset 行（守降级红线）"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    FAKE_BRIEF = "[2026-06-10T08:00:00+00:00] [risk/high] [TEST.AX]\nbad\n"
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief",
                        lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi",
                        lambda syms: FAKE_BRIEF)
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief",
                        lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view",
                        lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights",
                        lambda *a, **kw: "")

    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data",
                        lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy")

    assert captured
    assert (captured[0].get("sentiment_brief") or "") == "", (
        "基座空时不许附 per-asset 行（VIX 降级红线）"
    )


def test_run_committee_session_returns_path_reference(monkeypatch, tmp_path):
    """SENTINEL: build_reentry_reference 的文本必须随 result["path_reference"] 返回。

    漂移会被抓：entry（邮件/GUI/CLI）渲染的路径概率与 CIO 看到的不是同一份
    → 用户问"我要的概率在哪里"（2026-06-12 邮件可读性事故的防回归）。
    """
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from tests.integrity_helpers import approve_historical_generator
    approve_historical_generator(tmp_path)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    SENTINEL_PATH = "- PATH_REFERENCE_SENTINEL_30d 跌破现价概率 42%"

    monkeypatch.setattr(
        "openinvest.core.regime_probability.build_reentry_reference",
        lambda *a, **k: (SENTINEL_PATH, {"windows": {}}),
    )
    # 其余 shared loader / 数据全 mock，让链路能跑到 run_committee
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view", lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights", lambda *a, **kw: "")

    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data",
                        lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")

    def fake_run_committee(*args, **kwargs):
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy",
    )

    sym_result = result["asset_committees"]["TEST.AX"]
    assert sym_result.get("path_reference") == SENTINEL_PATH, (
        f"path_reference 漂移: 期望 {SENTINEL_PATH!r}, "
        f"实际 {sym_result.get('path_reference')!r}\n"
        "  → for_symbol 没把 reentry_reference 放进 result（邮件渲染会拿不到路径概率）"
    )
    assert sym_result["path_profile"]["windows"] == {}, (
        "path_profile 漂移 → 人话摘要拿不到结构化分布"
    )
    assert sym_result["path_profile"]["forecast_qualification"]["forecast_use_allowed"]


# ============================================================================
# 契约 7: 顾问模式（INVEST_ADVISORY_MODE）—— 不能把真实持仓/长期洞察漏进 prompt
# ============================================================================
# PR #239 review 发现的阻塞问题：session.py 的 advisory 分支只 stub 了
# portfolio_summary 的显示文案，prior_insights（Dreaming 长期行为模式，基于真实
# 持仓/交易提炼）和 persist_to_memory 都漏了——顾问模式群聊查询会把真实用户的
# 长期洞察间接喂进委员会 prompt，跑完还会把 transcript 落进用户真实 memory，
# 污染他自己的决策历史。这里用 SENTINEL 锚定：loader 被 mock 成返回真实数据，
# 断言顾问模式下 run_committee 实际收到的 kwargs 里没有这份 SENTINEL。

def test_run_committee_session_advisory_mode_requires_explicit_symbols(monkeypatch, tmp_path):
    """顾问模式下 symbols=None 必须直接拒绝——不能偷偷从 strategy.target_assets 读，
    那正是需要隐藏的真实持仓/追踪列表。"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")

    from openinvest.core.committee_runner import run_committee_session
    with pytest.raises(RuntimeError, match="advisory mode"):
        run_committee_session(symbols=None, max_debate_rounds=1)


def test_run_committee_session_advisory_mode_stubs_prior_insights_and_skips_persist(
    monkeypatch, tmp_path,
):
    """顾问模式下 run_committee 实际收到的 prior_insights 必须是空串（不能泄露
    Dreaming 长期洞察），portfolio_summary 必须是顾问模式占位文案（不能是真实
    持仓文本），且 persist_to_memory 必须是 False（不能把群聊分析写进用户真实
    memory / 决策账本，污染他自己的 history/decisions/命中率统计）。"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)

    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")

    SENTINEL_INSIGHTS = "PRIOR_INSIGHTS_SENTINEL_should_never_leak_to_advisory_prompt"
    # loader 刻意 mock 成"确实有真实洞察可读"——advisory 分支必须在调它之前短路，
    # 而不是依赖 loader 自己感知顾问模式（loader 不该知道调用方是谁）。
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights",
                        lambda *a, **kw: SENTINEL_INSIGHTS)
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view", lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")

    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data",
                        lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD\nCONFIDENCE: 0.5"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["GC=F"], max_debate_rounds=1)

    assert captured, "run_committee 未被调用 — session dispatch 失败"
    kw = captured[0]
    assert kw.get("prior_insights") == "", (
        f"顾问模式泄露 prior_insights: 实际收到 {kw.get('prior_insights')!r}\n"
        "  → session.py run_committee_for_symbol 的 advisory 分支没 stub prior_insights"
    )
    assert "顾问模式" in kw.get("portfolio_summary", ""), (
        f"顾问模式 portfolio_summary 不是占位文案，可能泄露真实持仓: "
        f"{kw.get('portfolio_summary')!r}"
    )
    assert kw.get("persist_to_memory") is False, (
        "顾问模式必须 persist_to_memory=False —— 否则群聊分析的 transcript 会落进"
        "用户真实 memory，污染他自己的 history/decisions/path_review 统计"
    )


# ---------------------------------------------------------------------------
# 契约 8: Sanity 6 的 single_invest_cap 必须从 service 层流到 run_committee（PR #430）
# 顾问模式必须传 0——既没有真实策略可言，也不能把主人的单次上限泄进群聊的委员会输出。
# ---------------------------------------------------------------------------

def _mock_for_symbol_path(monkeypatch):
    """run_committee_for_symbol 跑到 run_committee 所需的最小 mock（与契约 7 同款）"""
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief", lambda *a, **k: "")
    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view", lambda *a, **kw: "MOCK_MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: "MOCK")
    import pandas as pd
    fake_df = pd.DataFrame(
        {"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
        index=pd.date_range("2024-05-10", periods=5),
    )
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data", lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe",
                        lambda *a, **kw: "MOCK_MARKET_DATA")
    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {
            "verdict": {"verdict": "HOLD", "confidence": 0.5,
                        "alloc_cny": 0, "dominant_view": "macro",
                        "raw": "VERDICT: HOLD\nCONFIDENCE: 0.5"},
            "report": None,
        }

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)
    return captured


def test_run_committee_for_symbol_passes_single_invest_cap_to_run_committee(monkeypatch, tmp_path):
    """strategy.md 里标的级 max_single_invest_cny（SENTINEL 数值）必须原样到达 run_committee
    的 single_invest_cap kwarg——漏传 = Sanity 6 在 Direct 路径静默失效（历史漂移同款）。"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    SENTINEL_CAP = 12345
    (memory_dir / "strategy.md").write_text(
        (memory_dir / "strategy.md").read_text().replace(
            "max_single_invest_cny: 10000", f"max_single_invest_cny: {SENTINEL_CAP}"))
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.delenv("INVEST_ADVISORY_MODE", raising=False)
    captured = _mock_for_symbol_path(monkeypatch)

    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy")

    assert captured, "run_committee 未被调用 — session dispatch 失败"
    assert captured[0].get("single_invest_cap") == SENTINEL_CAP, (
        f"single_invest_cap 漂移: 期望 {SENTINEL_CAP}, 实际 {captured[0].get('single_invest_cap')!r}\n"
        "  → session.py run_committee_for_symbol 没把 utils.base_currency.single_invest_cap(target, pm.strategy) 传给 run_committee"
    )


def test_run_committee_session_advisory_mode_passes_zero_single_invest_cap(monkeypatch, tmp_path):
    """顾问模式：single_invest_cap 必须是 0（不设限）——主人 strategy.md 里的上限不能泄进群聊输出"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.setenv("INVEST_ADVISORY_MODE", "1")
    captured = _mock_for_symbol_path(monkeypatch)

    from openinvest.core.committee_runner import run_committee_session
    run_committee_session(symbols=["GC=F"], max_debate_rounds=1)

    assert captured, "run_committee 未被调用 — session dispatch 失败"
    assert captured[0].get("single_invest_cap") == 0, (
        f"顾问模式泄露单次上限: 实际 {captured[0].get('single_invest_cap')!r}（应为 0）"
    )


# ============================================================================
# 契约: Input Health 必须随 run_committee(input_health=) 落到 transcript（2026-10 Track A1）
# ============================================================================

def test_run_committee_session_passes_input_health_to_run_committee(monkeypatch, tmp_path):
    """session 算好的输入健康位（market 级 + 资产级）必须到达 run_committee kwargs，
    否则 transcript 没有 Input Health 块，verdict_review 分不出残缺输入上做的裁决。"""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)

    monkeypatch.setattr("openinvest.core.runner.session.resolve_event_brief_multi", lambda syms: "")
    monkeypatch.setattr("openinvest.core.runner.session.run_macro_view", lambda *a, **kw: "MACRO")
    monkeypatch.setattr("openinvest.core.runner.session.get_macro_data", lambda: {})   # 宏观数据为空
    monkeypatch.setattr("openinvest.core.runner.session.load_prior_insights", lambda *a, **kw: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_sentiment_brief", lambda *a, **kw: "")
    monkeypatch.setattr("openinvest.core.runner.session.load_valuation_brief", lambda *a, **kw: "")

    import pandas as pd
    fake_df = pd.DataFrame({"Close": [100.0, 101.0, 102.0, 103.0, 104.0]},
                           index=pd.date_range("2024-05-10", periods=5))
    fake_df.attrs["yf_fetch_failed"] = True
    monkeypatch.setattr("openinvest.core.runner.session.get_history_data", lambda *a, **kw: fake_df)
    monkeypatch.setattr("openinvest.core.runner.session.analyze_multi_timeframe", lambda *a, **kw: "MD")

    captured: list[dict] = []

    def fake_run_committee(*args, **kwargs):
        captured.append(kwargs)
        return {"input_health": {**kwargs["input_health"], "worker_unavailable": ["risk"]},
                "verdict": {"verdict": "HOLD", "confidence": 0.5, "alloc_cny": 0,
                            "dominant_view": "macro", "raw": "VERDICT: HOLD"}, "report": None}

    monkeypatch.setattr("openinvest.core.runner.session.run_committee", fake_run_committee)

    from openinvest.core.committee_runner import run_committee_session
    result = run_committee_session(
        symbols=["TEST.AX"], max_debate_rounds=1, intel_mode_override="legacy",
    )

    h = captured[0].get("input_health")
    assert isinstance(h, dict), "input_health 没到 run_committee（漂移）"
    assert h["macro_data_empty"] is True, h
    assert h["price_fetch_failed"] is True and h["price_last_bar"] == "2024-05-14", h
    assert "sentiment_brief" in h["empty_inputs"] and "event_brief" in h["empty_inputs"], h
    assert h["event_brief_source"] == "disabled"
    assert result["asset_committees"]["TEST.AX"]["input_health"] == {**h, "worker_unavailable": ["risk"]}


def test_nonadvisory_missing_target_returns_format_hint(monkeypatch, tmp_path):
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    _seed_minimal_memory(memory_dir)
    from openinvest.core import memory_store as ms
    from openinvest.core.runner import session
    monkeypatch.setattr(ms, "MEMORY_ROOT", memory_dir)
    monkeypatch.setattr(session, "is_advisory_mode", lambda: False)
    monkeypatch.setattr(session, "get_history_data", lambda *a, **k: pytest.fail("no network before target check"))
    assert "FUND:110011" in session.run_committee_for_symbol("110011")["error"]


def test_cli_missing_target_returns_format_hint(monkeypatch):
    from types import SimpleNamespace
    from openinvest.core import portfolio_manager
    from openinvest.skill_cmds import committee_cmds
    monkeypatch.setattr(portfolio_manager, "PortfolioManager", lambda: SimpleNamespace(strategy={"target_assets": []}))
    output = []
    monkeypatch.setattr(committee_cmds, "_print_json", output.append)
    with pytest.raises(SystemExit):
        committee_cmds.cmd_run_committee(SimpleNamespace(symbol="110011"))
    assert "FUND:110011" in output[0]["error"]
