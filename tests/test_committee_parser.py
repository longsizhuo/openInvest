"""parse_cio_memo 的 sanity check 测试 — 防 LLM 过度自信 / prompt injection。"""
from __future__ import annotations

import pytest

from openinvest.core.config import reset_config, set_config_override
from openinvest.core.committee import (
    AGENT_UNAVAILABLE_MARKER,
    parse_cio_memo,
)


@pytest.fixture(autouse=True)
def _reset_config():
    """每个 test 重置 config 隔离状态。"""
    reset_config()
    yield
    reset_config()


def test_parse_basic():
    text = """
VERDICT: HOLD
CONFIDENCE: 0.7
DOMINANT_VIEW: macro
SUGGESTED_ALLOC_CNY: 0
"""
    r = parse_cio_memo(text)
    assert r["verdict"] == "HOLD"
    assert r["confidence"] == 0.7
    assert r["dominant_view"] == "macro"
    assert r["alloc_cny"] == 0


def test_self_confidence_does_not_rewrite_buy():
    """Uncalibrated confidence is a diagnostic, not market or funding evidence."""
    text = "VERDICT: BUY\nCONFIDENCE: 0.99\nDOMINANT_VIEW: quant\nSUGGESTED_ALLOC_CNY: 5000"
    r = parse_cio_memo(text)
    assert r["verdict"] == "BUY"
    assert r["confidence"] == 0.99
    assert r["_legacy_confidence_rule_shadow"]["applied"] is False
    assert r["alloc_cny"] == 5000


def test_high_confidence_hold_not_downgraded():
    """confidence 高但 verdict 不是 BUY 时不应改"""
    text = "VERDICT: HOLD\nCONFIDENCE: 0.99\nDOMINANT_VIEW: risk\nSUGGESTED_ALLOC_CNY: 0"
    r = parse_cio_memo(text)
    assert r["verdict"] == "HOLD"
    assert r["confidence"] == 0.99


@pytest.mark.parametrize("confidence",[0.94,0.95,0.99])
def test_buy_protections_compose_once_from_original_intent(confidence):
    r=parse_cio_memo(f"VERDICT: BUY\nCONFIDENCE: {confidence}\nSUGGESTED_ALLOC_CNY: 5000",defense_flag_on=True)
    assert r["_raw_proposal"]["verdict"]=="BUY"
    assert r["verdict"]=="ACCUMULATE" and r["alloc_cny"]==5000
    assert r["decision_status"]=="CONSTRAINED"
    assert r["_defense_downgrade"]=="buy_to_accumulate"


def test_defense_block_is_explicitly_constrained_not_market_hold():
    r=parse_cio_memo("VERDICT: ACCUMULATE\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 5000",defense_flag_on=True)
    assert r["verdict"]=="HOLD" and r["alloc_cny"]==0
    assert r["decision_status"]=="CONSTRAINED"
    assert r["hold_reason"]=="defense_accumulate_to_hold"


def test_aggressive_profile_cannot_turn_a_constrained_exit_into_a_buy():
    set_config_override({"verdict":{"risk_profile":"aggressive"}})
    memo="VERDICT: TRIM\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: -5000\nEXIT_INTENT: tactical_reentry"
    r=parse_cio_memo(memo,current_price=100,regime="uptrend")
    assert r["verdict"]=="HOLD" and r["alloc_cny"]==0
    assert r["decision_status"]=="CONSTRAINED"
    assert r["_raw_proposal"]["verdict"]=="TRIM"


def test_alloc_clamped_when_oversized():
    """单笔超过 ¥100k 大概率 LLM 输出错误，clamp 防误下单"""
    text = "VERDICT: BUY\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 999999"
    r = parse_cio_memo(text)
    assert r["alloc_cny"] == 100000
    assert r["_original_alloc"] == 999999


def test_alloc_negative_clamped():
    text = "VERDICT: SELL\nCONFIDENCE: 0.8\nSUGGESTED_ALLOC_CNY: -500000"
    r = parse_cio_memo(text)
    assert r["alloc_cny"] == -100000


def test_worker_unavailable_makes_direction_unclear():
    text = f"""
macro: {AGENT_UNAVAILABLE_MARKER} reason=retry_exhausted
quant: bullish strength 8
VERDICT: BUY
CONFIDENCE: 0.85
SUGGESTED_ALLOC_CNY: 8000
"""
    r = parse_cio_memo(text)
    assert r["verdict"] == "UNCLEAR" and r["decision_status"] == "DATA_UNTRUSTED"
    assert r["_raw_proposal"]["verdict"] == "BUY"
    assert r["confidence"] == 0.0 and r["alloc_cny"] == 0


def test_multiple_sanity_checks_can_combine():
    """既 unavailable 又 overconfident BUY → 应该被 unavailable 检查接管"""
    text = f"{AGENT_UNAVAILABLE_MARKER} reason=agent_not_constructed\nVERDICT: BUY\nCONFIDENCE: 0.99\nSUGGESTED_ALLOC_CNY: 5000"
    r = parse_cio_memo(text)
    assert r["verdict"] == "UNCLEAR"
    assert r["confidence"] == 0.0
    assert r["alloc_cny"] == 0


def test_cio_mentioning_marker_in_negation_not_forced():
    """CIO 写"无 [WORKER_UNAVAILABLE] 标记"不是 worker 失败（2026-09~10 live 6/6 强制 HOLD 均为此误判）"""
    text = (
        "Quant/Risk 均正常。三方无 [WORKER_UNAVAILABLE] 标记，也未出现 [WORKER_UNAVAILABLE]。\n"
        "VERDICT: ACCUMULATE\nCONFIDENCE: 0.62\nSUGGESTED_ALLOC_CNY: 3000"
    )
    brief = "QUANT: bullish 6\nRISK: ok，无 [WORKER_UNAVAILABLE]\n"
    r = parse_cio_memo(text, worker_brief=brief)
    assert r["verdict"] == "ACCUMULATE"
    assert r["confidence"] == 0.62
    assert "_original_confidence_unavailable" not in r


def test_unclear_verdict_when_missing():
    text = "随便写点东西没格式\nCONFIDENCE: 0.5"
    r = parse_cio_memo(text)
    assert r["verdict"] == "UNCLEAR"
    assert r["confidence"] == 0.5


def test_explicit_unclear_text_remains_non_actionable():
    result = parse_cio_memo("VERDICT: UNCLEAR\nCONFIDENCE: 0\nSUGGESTED_ALLOC_CNY: 8000")
    assert result["verdict"] == result["_raw_proposal"]["verdict"] == "UNCLEAR"
    assert result["alloc_cny"] == 0 and result["decision_status"] == "REVIEW_REQUIRED"


# ---------- config override 实时生效 ----------

def test_config_override_changes_only_the_legacy_audit_comparison():
    """Old configuration remains readable without regaining directional authority."""
    # 默认阈值 0.95，confidence=0.93 不触发降级
    text = "VERDICT: BUY\nCONFIDENCE: 0.93\nSUGGESTED_ALLOC_CNY: 5000"
    r1 = parse_cio_memo(text)
    assert r1["verdict"] == "BUY"

    # 改变旧比较阈值只能改变诊断，不改变方向
    set_config_override({"verdict": {"buy_confidence_overdrive": 0.90}})
    r2 = parse_cio_memo(text)
    assert r2["verdict"] == "BUY"
    assert r2["confidence"] == 0.93
    assert r2["_legacy_confidence_rule_shadow"]["threshold"] == .90
    assert r2["_legacy_confidence_rule_shadow"]["applied"] is False


def test_config_override_changes_alloc_ceiling():
    """set_config_override() 改变 alloc_cny_ceiling"""
    # 默认 ceiling ¥100k，¥50k 不 clamp
    text = "VERDICT: BUY\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 50000"
    r1 = parse_cio_memo(text)
    assert r1["alloc_cny"] == 50000

    # 把 ceiling 降到 ¥20k，¥50k 被 clamp
    set_config_override({"verdict": {"alloc_cny_ceiling": 20000}})
    r2 = parse_cio_memo(text)
    assert r2["alloc_cny"] == 20000


# ---------- CIO prompt TRIM 约束条件注入 ----------

def test_cio_prompt_trim_constraint_disabled_by_default():
    """默认阈值 0 → TRIM 约束段不出现在 prompt 里"""
    from openinvest.capabilities.committee.cio import build_cio_prompt
    prompt = build_cio_prompt({"symbol": "GC=F", "display_name": "黄金"})
    assert "TRIM 约束" not in prompt
    assert "不允许 TRIM" not in prompt


def test_cio_prompt_trim_constraint_enabled_via_override():
    """set_config_override 注入阈值 > 0 → TRIM 约束段出现"""
    set_config_override({"verdict": {
        "trim_no_trim_loss_pct": 5.0,
        "trim_caution_loss_pct": 10.0,
    }})
    from openinvest.capabilities.committee.cio import build_cio_prompt
    prompt = build_cio_prompt({"symbol": "GC=F", "display_name": "黄金"})
    assert "当前配置的旧择时减仓过滤" not in prompt
    assert "浮亏 < 5.0% 时不建议择时" not in prompt
    assert "卖出坐实亏损" not in prompt
    assert "5.0%" not in prompt
    assert "10.0%" not in prompt


# ---------- EVENT_STANCE 是构成计数、不是方向信号（#210 下游）----------

def test_cio_and_quant_prompts_say_event_stance_is_not_directional():
    """CIO（文本 + JSON 模式）和 Quant opening prompt 都要带这句提示"""
    from openinvest.capabilities.committee.cio import build_cio_prompt
    from openinvest.capabilities.committee.quant import build_quant_prompt
    asset = {"symbol": "GC=F", "display_name": "黄金"}
    note = "`EVENT_STANCE` 行只是近期事件按 risk / opportunity / neutral 标签的**构成计数**，不是方向信号"
    for prompt in (
        build_cio_prompt(asset),
        build_cio_prompt(asset, json_mode=True),
        build_quant_prompt(asset, "opening"),
    ):
        assert note in prompt


# ---------- 现金仓位机会成本规则开关（ADR-024）----------

def test_cio_prompt_cash_opp_cost_directive_when_off_by_default():
    """默认（rule OFF）→ 注入"机会成本规则已被用户关闭"directive，作废低集中度强制加仓"""
    from openinvest.capabilities.committee.cio import build_cio_prompt
    prompt = build_cio_prompt({"symbol": "GC=F", "display_name": "黄金"})
    assert "CASH_DEPLOYMENT_MIN" not in prompt
    assert "现金仓位机会成本规则已被用户关闭" not in prompt


def test_cash_preference_does_not_create_a_universal_buy_obligation():
    """An opt-in preference does not turn a generic ratio into user authority."""
    set_config_override({"verdict": {"cash_opportunity_cost_rule_enabled": True}})
    from openinvest.capabilities.committee.cio import build_cio_prompt
    prompt = build_cio_prompt({"symbol": "GC=F", "display_name": "黄金"})
    assert "现金仓位机会成本规则已被用户关闭" not in prompt
    # 原规则文本仍在（占位符为空串，规则段保留）
    assert "现金运用偏好当前启用" in prompt
    assert "不允许给 HOLD" not in prompt


# ---------- Sanity check 4: 集中度 lens 关 → concentration-TRIM 强制 HOLD ----------
# 2026-06-23：solvency 自动兜底（"兜底充足 ⇒ 账户内集中度高不算风险"）已移除——它在
# 事后悄悄反转 CIO 的减仓、掩盖真实集中度风险，且只在 parse 层动手、prompt 层不知情，
# 导致"CIO 据理力争减仓 vs 裁决 HOLD"的自相矛盾。集中度是否构成约束，只由显式 lens
# 开关说了算（关 lens 时同时在 Risk/CIO prompt 软抑制 + 这里硬兜底，两层一致）。

def _trim_text(reason: str = "concentration") -> str:
    return (
        f"VERDICT: TRIM\n"
        f"CONFIDENCE: 0.7\n"
        f"DOMINANT_VIEW: risk\n"
        f"SUGGESTED_ALLOC_CNY: -5000\n"
        f"TRIM_REASON: {reason}\nEXIT_INTENT: risk_reduction\n"
    )


def test_parse_cio_memo_rejects_solvency_strong_kwarg():
    """solvency 自动兜底已移除 → parse_cio_memo 不再接受 solvency_strong（防回潮）"""
    with pytest.raises(TypeError):
        parse_cio_memo(_trim_text("concentration"), solvency_strong=True)


def test_concentration_trim_visible_when_lens_on():
    """lens 显式开 → concentration-TRIM 如实保留，不被任何写死兜底掩盖"""
    set_config_override({"verdict": {"concentration_lens_enabled": True}})
    r = parse_cio_memo(_trim_text("concentration"))
    assert r["verdict"] == "TRIM"
    assert r["trim_reason"] == "concentration"
    assert r["confidence"] == 0.7
    assert r["alloc_cny"] == -5000
    assert "_concentration_lens" not in r


def test_non_concentration_trim_visible_when_lens_on():
    """lens 开 → stop_loss / bearish 等真实风险 TRIM 一律如实保留"""
    for reason in ("stop_loss", "bearish"):
        r = parse_cio_memo(_trim_text(reason))
        assert r["verdict"] == "TRIM"
        assert r["trim_reason"] == reason
        assert r["confidence"] == 0.7
        assert r["alloc_cny"] == -5000


def test_trim_reason_extraction():
    """TRIM_REASON 正确提取；HOLD + N/A → None"""
    assert parse_cio_memo(_trim_text("bearish"))["trim_reason"] == "bearish"
    r2 = parse_cio_memo("VERDICT: HOLD\nCONFIDENCE: 0.5\nTRIM_REASON: N/A\n")
    assert r2["trim_reason"] is None
    assert r2["verdict"] == "HOLD"


# ---------- 集中度 lens 开关 (concentration_lens_enabled) ----------

def test_concentration_lens_off_forces_hold():
    """lens 关 → concentration-TRIM 强制 HOLD（移除 solvency 后唯一的集中度兜底路径）"""
    set_config_override({"verdict": {"concentration_lens_enabled": False}})
    r = parse_cio_memo(_trim_text("concentration"))
    assert r["verdict"] == "HOLD"
    assert r["_original_verdict"] == "TRIM"
    assert r["trim_reason"] is None
    assert r["alloc_cny"] == 0
    assert r["confidence"] <= 0.4
    assert r["_concentration_lens"] == "disabled"


def test_concentration_lens_off_by_default_forces_hold():
    """默认 lens 关（ADR-020，2026-06-25）→ concentration-TRIM 默认即被 force-HOLD，无需显式 override"""
    r = parse_cio_memo(_trim_text("concentration"))
    assert r["verdict"] == "HOLD"
    assert r["_original_verdict"] == "TRIM"
    assert r["_concentration_lens"] == "disabled"


def test_concentration_lens_off_keeps_stop_loss_trim():
    """lens 关只压"超配"，真实风险（stop_loss）TRIM 不受影响"""
    set_config_override({"verdict": {"concentration_lens_enabled": False}})
    r = parse_cio_memo(_trim_text("stop_loss"))
    assert r["verdict"] == "TRIM"
    assert r["trim_reason"] == "stop_loss"
    assert r["alloc_cny"] == -5000


def test_cio_prompt_no_concentration_directive_when_lens_on():
    """lens 显式开 → CIO prompt 不含关闭指令"""
    set_config_override({"verdict": {"concentration_lens_enabled": True}})
    from openinvest.capabilities.committee.cio import build_cio_prompt
    prompt = build_cio_prompt({"symbol": "GC=F", "display_name": "黄金"})
    assert "集中度 lens 已被用户关闭" not in prompt


def test_cio_prompt_concentration_directive_on_when_lens_disabled():
    """lens 关 → CIO prompt 注入关闭指令"""
    set_config_override({"verdict": {"concentration_lens_enabled": False}})
    from openinvest.capabilities.committee.cio import build_cio_prompt
    prompt = build_cio_prompt({"symbol": "GC=F", "display_name": "黄金"})
    assert "集中度分析当前未启用（配置状态）" in prompt
    assert "不得编造 CONCENTRATION_PCT" in prompt
    assert "这不证明用户选择了单资产或刻意集中策略" in prompt
    assert "集中度 lens 已被用户关闭" not in prompt


def test_risk_officer_prompt_concentration_directive_both_rounds():
    """lens 关 → Risk Officer opening + rebuttal 两轮 prompt 都注入关闭指令"""
    from openinvest.capabilities.committee.risk_officer import build_risk_officer_prompt
    asset = {"symbol": "GC=F", "display_name": "黄金"}
    set_config_override({"verdict": {"concentration_lens_enabled": True}})
    assert "集中度 lens 已关闭" not in build_risk_officer_prompt(asset)
    set_config_override({"verdict": {"concentration_lens_enabled": False}})
    for round_label in ("opening", "rebuttal"):
        prompt = build_risk_officer_prompt(asset, round_label=round_label)
        assert "集中度 lens 已关闭" in prompt
        assert "不要提及、估算或换算该资产占总资产的比例" in prompt
    # 最坏情景字段是绝对金额（两种 lens 同一模板），不再要"整体损失百分比"——缺数时模型会自编占比
    opening = build_risk_officer_prompt(asset)
    assert "WORST_CASE_LOSS_CNY_AT_-20" in opening and "WORST_CASE_LOSS_PCT" not in opening


def test_concentration_rules_removed_from_templates_when_lens_off():
    """2026-10-11 插件实测：lens 关时只在前面加"忽略下方集中度规则"挡不住——Risk 照模板
    CONCENTRATION_PCT 字段自算 16.7%，CIO 引为"仓位仅 16.7%"。lens 关时模板里集中度专属
    的字段 / 标准 / 升级规则整块删掉；lens 开时逐字保留。"""
    from openinvest.capabilities.committee.cio import build_cio_prompt
    from openinvest.capabilities.committee.risk_officer import build_risk_officer_prompt
    asset = {"symbol": "GC=F", "display_name": "黄金"}
    for lens in (True, False):
        set_config_override({"verdict": {"concentration_lens_enabled": lens}})
        r1 = build_risk_officer_prompt(asset)
        r2 = build_risk_officer_prompt(asset, round_label="rebuttal")
        cio = build_cio_prompt(asset)
        assert ("CONCENTRATION_PCT: <" in r1) == lens
        assert "PWM 行业标准" not in r1 and "CONCENTRATION_PCT > 60%" not in r1
        assert ("集中度仅引用账户已给数据与真实用户约束" in r2) == lens
        assert ("集中度仅按完整账户数据与明确用户上限评估" in cio) == lens
        assert "<!-- lens:" not in r1 + r2 + cio  # 标记本身从不进 prompt


def test_strip_concentration_field_from_risk_output_when_lens_off():
    from openinvest.core.committee.cio_parse import _strip_concentration_if_lens_off
    out = "SIGNAL: ok\nSTRENGTH: 2\nCONCENTRATION_PCT: 16.7%\nDRY_POWDER_CNY: 50000\n"
    set_config_override({"verdict": {"concentration_lens_enabled": False}})
    assert _strip_concentration_if_lens_off(out) == "SIGNAL: ok\nSTRENGTH: 2\nDRY_POWDER_CNY: 50000\n"
    assert "CONCENTRATION" not in _strip_concentration_if_lens_off("**CONCENTRATION_PCT**：16.7%")
    set_config_override({"verdict": {"concentration_lens_enabled": True}})
    assert _strip_concentration_if_lens_off(out) == out


def test_committee_prompts_follow_english_mode_and_keep_parser_markers():
    """INVEST_LANG=en 时自然语言切英文，但结构化解析锚点仍要求保持英文。"""
    from openinvest.capabilities.committee.cio import build_cio_prompt
    from openinvest.capabilities.committee.macro_strategist import build_macro_strategist_prompt
    from openinvest.capabilities.committee.quant import build_quant_prompt
    from openinvest.capabilities.committee.risk_officer import build_risk_officer_prompt

    set_config_override({"language": {"invest_lang": "en"}})
    asset = {"symbol": "GC=F", "display_name": "Gold"}

    quant_prompt = build_quant_prompt(asset)
    risk_prompt = build_risk_officer_prompt(asset)
    cio_prompt = build_cio_prompt(asset)
    macro_prompt = build_macro_strategist_prompt()

    assert "Produce your analysis in English." in quant_prompt
    assert "Produce your analysis in English." in risk_prompt
    assert "Produce your analysis in English." in macro_prompt
    assert "Produce your analysis memo in English." in cio_prompt
    assert "Keep all required section headers" in cio_prompt
    assert "VERDICT, CONFIDENCE, DOMINANT_VIEW" in cio_prompt
    assert "All free-text field values after the fixed English field names must also be in English." in quant_prompt
    assert "All free-text field values after the fixed English field names must also be in English." in risk_prompt
    assert "All free-text field values after the fixed English field names must also be in English." in macro_prompt
    assert "All free-text field values after the fixed English field names must also be in English." in cio_prompt


def test_committee_prompts_default_to_chinese_mode():
    from openinvest.capabilities.committee.cio import build_cio_prompt
    from openinvest.capabilities.committee.quant import build_quant_prompt

    asset = {"symbol": "GC=F", "display_name": "黄金"}
    assert "请使用中文输出你的分析。" in build_quant_prompt(asset)
    assert "请使用中文输出你的分析备忘。" in build_cio_prompt(asset)


def test_rebuttal_char_limit_survives_language_localization():
    """localize_prompt_output_requirements 只应删掉「必须中文回复」这个短语，
    不应连累同一行捆绑的字数/格式约束（quant_rebuttal.md / risk_officer_rebuttal.md）。
    这是回归测试：早期实现按整行删除，导致 Round 2 rebuttal 静默丢失 ≤150/≤120 字上限。"""
    from openinvest.capabilities.committee.quant import build_quant_prompt
    from openinvest.capabilities.committee.risk_officer import build_risk_officer_prompt

    asset = {"symbol": "GC=F", "display_name": "黄金"}
    quant_rebuttal = build_quant_prompt(asset, round_label="rebuttal")
    risk_rebuttal = build_risk_officer_prompt(asset, round_label="rebuttal")

    assert "必须中文回复" not in quant_rebuttal
    assert "CHANGE_BASIS:" in quant_rebuttal
    assert "RISK_EVIDENCE:" in quant_rebuttal

    assert "必须中文回复" not in risk_rebuttal
    assert "CHANGE_BASIS:" in risk_rebuttal
    assert "MARKET_RISK_BASELINE:" in risk_rebuttal
    assert "ADJUSTED_STRENGTH:" in risk_rebuttal


# ---------- Sanity check 5: TRIM 必须给低于现价的买回点，否则降级 HOLD ----------

def _trim_reentry_text(reentry_price="950", reason="bearish") -> str:
    rp = f"REENTRY_PRICE: {reentry_price}\n" if reentry_price is not None else ""
    return (
        "VERDICT: TRIM\n"
        "CONFIDENCE: 0.8\n"
        "DOMINANT_VIEW: quant\n"
        "SUGGESTED_ALLOC_CNY: -5000\n"
        f"TRIM_REASON: {reason}\n"
        f"EXIT_INTENT: {'tactical_reentry' if reason == 'bearish' else 'risk_reduction'}\n"
        f"{rp}"
        "REENTRY_CONDITION: 价格跌至 ¥950 且 RSI<40\n"
        "EXPECTED_PATH: range_bound 顶部，30d 内 55% 概率跌破现价\n"
    )


def test_sanity5_reentry_below_current_keeps_trim():
    """买回点 ¥950 < 现价 ¥1000 → TRIM 成立，保留"""
    r = parse_cio_memo(_trim_reentry_text("950"), current_price=1000.0)
    assert r["verdict"] == "TRIM"
    assert r["reentry_price"] == 950.0
    assert r["reentry_condition"] and r["expected_path"]


def test_sanity5_reentry_at_or_above_current_forces_hold():
    """买回点 ≥ 现价 → 卖了高价接回 = 纯亏 → 降级 HOLD"""
    r = parse_cio_memo(_trim_reentry_text("1050"), current_price=1000.0)
    assert r["verdict"] == "HOLD"
    assert r["_original_verdict"] == "TRIM"
    assert r["_sanity5_reason"] == "reentry_not_below_current"


def test_sanity5_block_keeps_pre_rule_alloc_for_ledger():
    """被否的 TRIM 金额要进反事实账本和日报。曾写到没人读的 _original_alloc_sanity5，
    _intervention_record 读 _original_alloc 拿到 _force_hold 后的 0 → delta_exposure 恒为 0。"""
    from openinvest.core.runner.intervention import _intervention_record
    r = parse_cio_memo(_trim_reentry_text("1050"), current_price=1000.0)
    rec = _intervention_record("X", "range_bound", 1000.0, r, False)
    assert rec["original_alloc"] == -5000 and rec["delta_exposure_cny"] == -5000


def test_sanity5_reentry_missing_forces_hold():
    """TRIM 但没给 REENTRY_PRICE → 降级 HOLD"""
    r = parse_cio_memo(_trim_reentry_text(None), current_price=1000.0)
    assert r["verdict"] == "HOLD"
    assert r["_sanity5_reason"] == "reentry_missing"


def test_unknown_exit_intent_is_review_required_not_a_tactical_hold():
    text=_trim_reentry_text(None).replace("EXIT_INTENT: tactical_reentry\n","")
    result=parse_cio_memo(text,current_price=1000)
    assert result["verdict"]=="TRIM" and result["decision_status"]=="REVIEW_REQUIRED"
    assert result["qualification_reason"]=="exit_intent_unknown"
    assert result["alloc_cny"]==0 and result["_original_alloc"]==-5000
    assert "_sanity5_reason" not in result


def test_sanity5_skipped_without_current_price():
    """current_price 未知（如存档 re-parse）→ Sanity5 不强制，保留原 verdict"""
    r = parse_cio_memo(_trim_reentry_text("1050"), current_price=None)
    assert r["verdict"] == "TRIM"


def test_sanity5_reentry_price_parses_currency_and_commas():
    """REENTRY_PRICE 支持 ¥ 和千分位"""
    txt = _trim_reentry_text("¥1,234.56")
    r = parse_cio_memo(txt, current_price=2000.0)
    assert r["reentry_price"] == 1234.56
    assert r["verdict"] == "TRIM"


# ---------- Sanity check 6：用户单次入场上限 ----------

def test_single_invest_cap_clamps_buy_side_and_records_intervention():
    """买侧金额超用户单次上限 → 钳到上限、方向不变、带 intervention 标记（rule=single_invest_cap）"""
    from openinvest.core.committee_runner import _intervention_record
    text = "VERDICT: ACCUMULATE\nCONFIDENCE: 0.7\nDOMINANT_VIEW: quant\nSUGGESTED_ALLOC_CNY: 30000"
    r = parse_cio_memo(text, single_invest_cap=10000)
    assert r["verdict"] == "ACCUMULATE"          # 方向不变
    assert r["alloc_cny"] == 10000
    assert r["_original_alloc"] == 30000
    assert r["_single_invest_cap"] == 10000
    rec = _intervention_record("GC=F", "uptrend", 100.0, r, atr_defense_on=False)
    assert rec["rule"] == "single_invest_cap"
    assert rec["original_verdict"] == rec["final_verdict"] == "ACCUMULATE"
    assert rec["original_alloc"] == 30000.0 and rec["final_alloc"] == 10000.0
    assert rec["delta_exposure_cny"] == 20000.0
    # memo 末尾那句人话
    from openinvest.core.committee.cio_parse import single_invest_cap_note
    note = single_invest_cap_note(r)
    assert "金额已按单次上限 ¥10,000 钳制" in note and "¥30,000" in note


def test_single_invest_cap_zero_or_none_means_unlimited():
    text = "VERDICT: ACCUMULATE\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 30000"
    for cap in (0, None):
        r = parse_cio_memo(text, single_invest_cap=cap)
        assert r["alloc_cny"] == 30000
        assert "_single_invest_cap" not in r and "_original_verdict" not in r
    from openinvest.core.committee.cio_parse import single_invest_cap_note
    assert single_invest_cap_note(r) == ""


def test_single_invest_cap_within_cap_untouched():
    r = parse_cio_memo("VERDICT: ACCUMULATE\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 8000",
                       single_invest_cap=10000)
    assert r["alloc_cny"] == 8000 and "_single_invest_cap" not in r


def test_single_invest_cap_leaves_sell_side_alone():
    """字段语义是"入场"上限：减仓（负 alloc）不受约束，防御性卖出不被缩成小单"""
    text = ("VERDICT: TRIM\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: -30000\n"
            "TRIM_REASON: bearish\nEXIT_INTENT: risk_reduction\nREENTRY_PRICE: 50")
    r = parse_cio_memo(text, single_invest_cap=10000, current_price=100.0)
    assert r["verdict"] == "TRIM" and r["alloc_cny"] == -30000
    assert "_single_invest_cap" not in r


def test_single_invest_cap_ignores_non_buy_verdicts():
    """钳制只管入场（BUY/ACCUMULATE）：HOLD/TRIM/SELL 带正数金额不钳、不记干预、不加"钳制"句。"""
    from openinvest.core.committee.cio_parse import single_invest_cap_note
    for v in ("HOLD", "SELL"):
        r = parse_cio_memo(f"VERDICT: {v}\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 25000",
                           single_invest_cap=1000)
        assert r["verdict"] == v and r["alloc_cny"] == (0 if v == "HOLD" else 25000)
        assert "_single_invest_cap" not in r and single_invest_cap_note(r) == ""


def test_single_invest_cap_note_says_per_order_not_daily():
    """agent 曾把"单次上限"讲成"当日额度"——note 必须写明是每笔上限、可分多笔。"""
    from openinvest.core.committee.cio_parse import single_invest_cap_note
    r = parse_cio_memo("VERDICT: ACCUMULATE\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 4800",
                       single_invest_cap=1000)
    note = single_invest_cap_note(r)
    assert "每笔建议金额上限" in note and "非当日额度" in note and "可分多笔" in note


def test_single_invest_cap_runs_after_ceiling_and_keeps_true_original():
    """Sanity 2（±100k 天文数字钳）先、Sanity 6 后；_original_alloc 保住最初的 LLM 原值"""
    r = parse_cio_memo("VERDICT: BUY\nCONFIDENCE: 0.7\nSUGGESTED_ALLOC_CNY: 999999",
                       single_invest_cap=15000)
    assert r["alloc_cny"] == 15000 and r["_original_alloc"] == 999999


def test_single_invest_cap_resolver_target_level_wins():
    """标的级 cap 优先于策略级；标的级显式 0 = 该标的不设限（ESOP 口径）；两级都缺 → 0"""
    from openinvest.utils.base_currency import single_invest_cap
    assert single_invest_cap({"max_single_invest_cny": 15000}, {"max_single_invest_cny": 10000}, "CNY") == 15000
    assert single_invest_cap({}, {"max_single_invest_cny": 10000}, "CNY") == 10000
    assert single_invest_cap({"max_single_invest_cny": 0}, {"max_single_invest_cny": 10000}, "CNY") == 0
    assert single_invest_cap({}, {}, "CNY") == 0
    with pytest.raises(ValueError,match="invalid single investment limit"):
        single_invest_cap({"max_single_invest_cny":"bogus"},{},"CNY")


def test_single_invest_cap_is_last_clamp_so_forced_hold_wins():
    """Sanity 6 必须是最后一道：后续规则把裁决打成 HOLD/0 时，不留 cap 标记、不出"方向不变"那句、
    也不往 single_invest_cap 名下记干预（PR #430 评审 🟡2）。"""
    from openinvest.core.committee_runner import _intervention_record
    from openinvest.core.committee.cio_parse import single_invest_cap_note
    text = "VERDICT: ACCUMULATE\nCONFIDENCE: 0.8\nDOMINANT_VIEW: quant\nSUGGESTED_ALLOC_CNY: 30000"
    # 必需角色失败使方向未知，不产生资金上限干预记录。
    r = parse_cio_memo(text, single_invest_cap=10000,
                       worker_brief=f"{AGENT_UNAVAILABLE_MARKER} reason=retry_exhausted")
    assert r["verdict"] == "UNCLEAR" and r["alloc_cny"] == 0
    assert "_single_invest_cap" not in r and single_invest_cap_note(r) == ""
    assert _intervention_record("GC=F", "uptrend", 100.0, r, atr_defense_on=False) is None
    # 快崩防御 ACCUMULATE→HOLD：干预归因是 defense，原值 30000 完整进账本，不是 cap
    d = parse_cio_memo(text, single_invest_cap=10000, defense_flag_on=True)
    assert d["verdict"] == "HOLD" and d["alloc_cny"] == 0 and "_single_invest_cap" not in d
    rec = _intervention_record("GC=F", "uptrend", 100.0, d, atr_defense_on=True)
    assert rec["rule"] == "defense_accumulate_to_hold" and rec["original_alloc"] == 30000.0


def test_cio_and_quant_prompts_no_longer_cite_unsourced_77pct_rule():
    """CIO applies the same trend and risk checks to each exposure choice."""
    from pathlib import Path
    from openinvest.capabilities import committee as _c
    base = Path(_c.__file__).parent
    cio = (base / "cio" / "cio.md").read_text(encoding="utf-8")
    quant = (base / "quant" / "quant.md").read_text(encoding="utf-8")
    assert "77%" not in cio and "77%" not in quant
    assert "uptrend 中的 ACCUMULATE 怀疑清单" not in cio
    assert "对维持、增加和降低敞口，使用同一组当前趋势、波动和风险证据" in cio
    assert "趋势延续与衰竭检查（上涨与下跌对称）" in quant
