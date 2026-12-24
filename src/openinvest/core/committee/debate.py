"""debate — 委员会主流程：CommitteeReport + 多轮 cross-challenge 编排（从 core/committee.py 拆分，逻辑逐字不变）。

职责：`CommitteeReport` dataclass（含 to_cio_brief）+ 收敛判定（`_extract_signal_strength`
/ `_check_convergence`）+ 辩论历史拼装 `_format_debate_history` + 主入口 `run_committee`
（Round 1 独立陈述 → Round 2..N cross-challenge → CIO 综合 → parse + persist）。

关键：run_committee 在本模块命名空间内解析 `_create_agent` / `_ask` / `_parallel_ask`
（agent_io）、`parse_cio_memo` / `regime_label_from_text` / `_extract_concentration_from_summary`
/ `_override_concentration_in_risk_output`（cio_parse）、`_persist`（persist），因此
这些名字必须在本模块顶部用 `from core.committee.<sub> import <name>` 引入（落进 debate
命名空间）——测试/脚本的 monkeypatch 钉的就是 core.committee.debate.* 这些名字。
绝不写 `from core.committee import ...`（会触发半初始化包反向求值 → ImportError）。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass,field
from typing import Any, Callable, Dict, List, Optional, Tuple

from openinvest.capabilities.committee.cio import build_cio_prompt
from openinvest.capabilities.committee.quant import build_quant_prompt
from openinvest.capabilities.committee.risk_officer import build_risk_officer_prompt
from openinvest.core.committee.agent_io import _ask, _create_agent, _parallel_ask
from openinvest.core.committee.cio_parse import (
    _extract_concentration_from_summary,
    _override_concentration_in_risk_output,
    _strip_concentration_if_lens_off,
    parse_cio_memo,
    regime_label_from_text,
    single_invest_cap_note,
)
from openinvest.core.committee.persist import _persist
from openinvest.utils.base_currency import alloc_ceiling, base_currency

log = logging.getLogger(__name__)

# 辩论纯核已迁 debate_calc（ADR-026）——导回保持历史导出面（含 façade __all__ 链）
from openinvest.core.committee.debate_calc import (  # noqa: F401
    _SIGNAL_RE,
    _STRENGTH_RE,
    _check_convergence,
    _extract_signal_strength,
    _format_debate_history,
)


@dataclass
class CommitteeReport:
    """4 角色 + cross-challenge round 的完整输出"""
    asset: Dict[str, Any]
    macro_view: str = ""              # 跨资产共享
    quant_view: str = ""              # Round 1: Quant 独立陈述
    risk_view: str = ""               # Round 1: Risk Officer 独立陈述
    quant_adjusted: str = ""          # Round 2: Quant 看到 Risk 后调整
    risk_adjusted: str = ""           # Round 2: Risk 看到 Quant 后调整
    cio_memo: str = ""                # Round 3: CIO 综合
    cio_raw_response: str = ""
    cio_attempts: List[str] = field(default_factory=list)
    reasoning_review: Dict[str,Any] = field(default_factory=dict)
    market_data: str = ""
    portfolio_summary: str = ""
    prior_insights: str = ""
    sentiment_brief: str = ""         # 市场情绪表盘（确定性：VIX 分位 + CNN F&G，跨资产共享）
    valuation_brief: str = ""         # 估值（确定性：trailing PE + 价格分位，仅权益类，per-asset）
    regime_brief: str = ""
    analysis_as_of: Optional[str] = None
    source_macro_data: str = ""
    source_event_brief: str = ""
    historical_qualification: Dict[str,Any] = field(default_factory=dict)
    position_facts: Dict[str,Any] = field(default_factory=dict)
    market_reference: Dict[str,Any] = field(default_factory=dict)
    cio_model_memo: str = ""
    research_view: dict | None = None
    news_reaction: dict | None = None
    intel_context: Dict[str, str] = field(default_factory=dict)

    def to_cio_brief(self) -> str:
        """组装给 CIO 看的输入 - 含 cross-challenge round 后的调整"""
        from openinvest.core.committee.evidence import (
            cio_source_context, descriptive_risk_context, news_reaction_context, research_context,
        )
        from openinvest.services.position_facts import (
            market_reference_context, position_facts_context, position_inputs_at, position_scenario_context,
        )
        position = position_inputs_at(self.position_facts, self.analysis_as_of)
        lines = [
            f"=== ASSET: {self.asset.get('display_name', self.asset.get('symbol'))} ===",
            cio_source_context(self.market_data, self.regime_brief, self.analysis_as_of,
                               macro_data=self.source_macro_data, event_brief=self.source_event_brief,
                               historical_qualification=self.historical_qualification) + research_context(self.research_view)
            + descriptive_risk_context(self.research_view) + news_reaction_context(self.news_reaction),
            f"\n=== MACRO STRATEGIST (跨资产共享) ===\n{self.macro_view}",
        ]
        if position:
            lines.append(position_facts_context(position))
        if self.market_reference:
            lines.append(market_reference_context(self.market_reference)
                         + position_scenario_context(position, self.market_reference))
        # 确定性事实块（必须纳入推理，非投票）：估值 + 情绪表盘
        if self.valuation_brief:
            lines.append(
                f"\n=== VALUATION (来源、时点及适用范围须核对) ===\n{self.valuation_brief}"
            )
        if self.sentiment_brief:
            lines.append(
                f"\n=== MARKET SENTIMENT 表盘 (区分当前观测、历史参考与未知) ===\n{self.sentiment_brief}"
            )
        cio_intel = (self.intel_context or {}).get("cio")
        if cio_intel:
            lines.append(f"\n{cio_intel}")
        lines.extend([
            "\n=== ROUND 1 (独立陈述) ===",
            f"\n--- QUANT ---\n{self.quant_view}",
            f"\n--- RISK OFFICER ---\n{self.risk_view}",
            *( ["\n=== ROUND 2 (cross-challenge 后的调整) ===",
                f"\n--- QUANT 调整 ---\n{self.quant_adjusted}",
                f"\n--- RISK 调整 ---\n{self.risk_adjusted}"] if self.quant_adjusted or self.risk_adjusted else
               ["\n=== ROUND COVERAGE ===\n本次未提供自然第二轮输出；不能当成两轮已经一致。"] ),
            f"\n=== USER PORTFOLIO CONTEXT ===\n{self.portfolio_summary}",
        ])
        if self.prior_insights:
            lines.append(f"\n=== LONG-TERM INSIGHTS (Dreaming) ===\n{self.prior_insights}")
        return "\n".join(lines)










def run_committee(
    asset: Dict[str, Any],
    market_data: str,
    macro_view: str,
    portfolio_summary: str,
    prior_insights: str = "",
    regime_brief: str = "",
    reentry_reference: str = "",
    current_price: Optional[float] = None,
    sentiment_brief: str = "",
    valuation_brief: str = "",
    *,
    atr_defense_on: bool = False,
    defense_dca: Optional[Dict[str, Any]] = None,
    single_invest_cap: Optional[int] = None,
    persist_to_memory: bool = True,
    max_debate_rounds: int = 1,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    input_health: Optional[Dict[str, Any]] = None,
    source_macro_data: str = "",
    source_event_brief: str = "",
    research_view: dict | None = None,
    news_reaction: dict | None = None,
    verification_memory_root=None,
    execution_constraint_facts=None,
    historical_qualification=None,
    position_facts=None,
    market_reference=None,
    forecast_evaluation=None,
    named_gold_close=None,
    intel_context: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """对单个资产跑 Macro + Quant/Risk 多轮辩论 + CIO

    Args:
        regime_brief: core.regime.format_regime_brief 的输出
        atr_defense_on: 独立快崩防御的 ATR 腿（资产级，atr_pct ≥ per-asset
            sentiment.atr_defense_spike_ratio，判定在 core/runner/session.py，调用方算好传入）。
            与 sentiment_brief 里的 VIX 哨兵（市场级）OR 后进 parse_cio_memo
            做确定性买侧降级。
        defense_dca: 黄金防御分批 DCA 闸（2026-06-13 裁决，wiki18 §5）。非 None =
            本资产是黄金且 gold_defense_dca_enabled，service 层算好的本批放行/暂拦决定
            （{"allow", "fraction", "reason", "tranche_idx"}）。防御触发时改"全拦"为
            "放行一批 or 按 spacing/quota 拦"。None = 非黄金/未启用 → 旧全拦行为。
        single_invest_cap: 用户单次入场上限（基准币种，调用方用
            utils.base_currency.single_invest_cap(target, strategy) 换好传入）。
            parse_cio_memo Sanity 6 据此钳买侧金额；None/0 = 不设限。
        max_debate_rounds: 辩论**总**轮数上限（含 Round 1 独立陈述）。cross-challenge 轮次是
            Round 2..max_debate_rounds，即 `range(2, max(2, max_debate_rounds + 1))`。
            - 1 = 只跑 Round 1，**不做 cross-challenge**（range 为空），daily_report / CLI 默认
            - 4 = 真讨论模式（live 端点用）：Round 1 + 最多 3 轮 cross-challenge，收敛后提前退出
        input_health: 调用方（session）算好的输入健康位（price_last_bar / empty_inputs /
            macro_data_empty …），原样透传给 _persist 写进 transcript 的 Input Health 块；
            本函数只补它自己知道的 model / cio_json_mode。None = 不带（旧调用零改）。
        progress_callback: 每个 stage 完成时调用，传 dict {phase, ...extra}
            phase 取值：
              - "round_1_start" / "round_1_done"
              - "round_N_start" / "round_N_done" (N=2..max_debate_rounds)
              - "converged" (提前退出)
              - "cio_start" / "cio_done"
    """
    from openinvest.core.committee.scenarios import market_citation_catalog, market_citation_prompt, visible_market_reference
    cutoff = (input_health or {}).get("analysis_as_of") or (input_health or {}).get("prepared_at")
    market_reference = visible_market_reference(market_reference, cutoff, (input_health or {}).get("native_bank_quote"))
    sym = asset["symbol"]

    def emit(phase: str, **extra: Any) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback({"phase": phase, **extra})
        except Exception as e:  # noqa: BLE001  callback 出错不能阻断主流程
            log.warning(f"progress callback fail: {e}")

    report = CommitteeReport(
        asset=asset,
        macro_view=macro_view,
        market_data=market_data,
        portfolio_summary=portfolio_summary,
        prior_insights=prior_insights,
        sentiment_brief=sentiment_brief,
        valuation_brief=valuation_brief,
        regime_brief=regime_brief,
        analysis_as_of=cutoff,
        intel_context=dict(intel_context or {}),
        source_macro_data=source_macro_data,
        source_event_brief=source_event_brief,
        historical_qualification=historical_qualification or {},
        position_facts=position_facts or {},
        market_reference=market_reference or {},
        research_view=research_view, news_reaction=news_reaction,
    )
    from openinvest.core.committee.agent_io import worker_output_status
    worker_calls=[];worker_outputs=[]
    converged=False
    def record_worker(role,round_label,text):
        call={"role":role,"round":round_label,**worker_output_status(text)}
        worker_calls.append(call);worker_outputs.append({"role":role,"round":round_label,"text":text})
        return call
    record_worker("macro","macro",macro_view)

    def finish(verdict, meta):
        if persist_to_memory:
            health = _persist(report, verdict, debate_meta=meta, input_health=input_health)
        else:
            from openinvest.core.committee.persist import build_input_health
            from openinvest.core.decision_evidence import enforce_input_health
            from openinvest.core.committee.scenarios import decision_display_memo
            health = build_input_health(report, verdict, meta, input_health)
            enforce_input_health(verdict, health)
            if verdict.get("scenario_validation"):
                report.cio_memo = decision_display_memo(verdict, report.cio_memo, verdict["scenario_validation"])
        return {"asset": sym, "verdict": verdict, "report": report, "debate": meta, "input_health": health}

    def provider_abort():
        failures=[call for call in worker_calls if call.get("used",True) and call.get("transport")=="failed"
                  and (call.get("http_status") in {401,402,403,404} or call.get("reason")=="agent_not_constructed")]
        if not failures:return None
        report.cio_memo="[QUALITY_ALERT] 模型服务的账户、鉴权或模型配置不可用；后续调用已停止，本次没有可用的委员会建议。"
        quant_raw=[row["text"] for row in worker_outputs if row["role"]=="quant"]
        risk_raw=[row["text"] for row in worker_outputs if row["role"]=="risk"]
        meta={"max_rounds":max_debate_rounds,"final_round":len(quant_raw),"converged":converged,
              "worker_calls":worker_calls,"worker_outputs":worker_outputs,"quant_history":quant_raw,"risk_history":risk_raw,
              "synthesis_performed":False,"termination":"provider_unavailable"}
        verdict={"verdict":"UNCLEAR","confidence":0.,"alloc_cny":0,"dominant_view":None,
                 "raw":report.cio_memo,"alloc_currency":base_currency(),"trim_reason":None,
                 "reentry_price":None,"reentry_condition":None,"expected_path":None,
                 "decision_status":"DATA_UNTRUSTED","hold_reason":"provider_unavailable",
                 "proposal_available":False,"raw_market_verdict":None,
                 "provider_failure":{"role":failures[0]["role"],"http_status":failures[0].get("http_status"),"reason":failures[0].get("reason")},
                 "reasoning_review":{"status":"unavailable","reason":"provider_unavailable"}}
        return finish(verdict, meta)

    aborted=provider_abort()
    if aborted:return aborted

    quant_history: List[str] = []   # Round 1, 2, ..., N
    risk_history: List[str] = []
    from openinvest.core.committee.evidence import (
        descriptive_risk_context, historical_reference_context, news_reaction_context, research_context,
    )
    research_block = research_context(research_view) + descriptive_risk_context(research_view) + news_reaction_context(news_reaction)
    regime_section = (
        f"# 市场 Regime (规则分类结果，不代表风险正常):\n{historical_reference_context(regime_brief,qualification=historical_qualification,kind='regime')}\n\n"
        if regime_brief else ""
    )

    # ===== Round 1: Quant 和 Risk 独立陈述（信息分隔 + 真并行）=====
    emit("round_1_start", round=1, mode="independent")

    valuation_section = (
        f"# 估值输入 (核对来源、时点与适用范围):\n{valuation_brief}\n\n"
        if valuation_brief else ""
    )
    sentiment_section = (
        f"# 市场情绪输入 (可能含历史参考或未知状态):\n{sentiment_brief}\n\n"
        if sentiment_brief else ""
    )
    quant_input_r1 = (
        f"# 资产: {asset.get('display_name', sym)} ({sym})\n"
        f"{regime_section}"
        f"# 市场数据 (技术指标 + 多周期):\n{market_data}\n\n"
        f"{valuation_section}"
        f"{sentiment_section}"
        f"请按 Quant Analyst 格式输出技术信号。{research_block}"
    )
    quant_intel = (intel_context or {}).get("quant")
    if quant_intel:
        quant_input_r1 += f"\n\n{quant_intel}"
    from openinvest.core.committee.evidence import (
        execution_constraints_context, risk_market_handoff, risk_opening_context, risk_rebuttal_context,
    )
    from openinvest.services.position_facts import position_inputs_at
    constraint_context=execution_constraints_context(single_invest_cap,execution_constraint_facts)
    risk_input_r1=risk_opening_context(asset,market_data,portfolio_summary,prior_insights=prior_insights,
        regime_brief=regime_brief,sentiment_brief=sentiment_brief,historical_qualification=historical_qualification,
        single_invest_cap=single_invest_cap,execution_constraint_facts=execution_constraint_facts,
        position_facts=position_inputs_at(position_facts, cutoff))
    if forecast_evaluation:
        market_question = (
            "\n\n=== REGISTERED MARKET QUESTION ===\n"
            "Assess this feed from the supplied anchor mark to the close after the specified number of sessions. "
            "Discuss shorter-term moves and execution costs separately.\n"
            + json.dumps(forecast_evaluation, ensure_ascii=False, sort_keys=True)
        )
        quant_input_r1 += market_question
        risk_input_r1 += market_question
    risk_input_r1 += research_block
    risk_intel = (intel_context or {}).get("risk")
    if risk_intel:
        risk_input_r1 += f"\n\n{risk_intel}"
    if market_reference:
        from openinvest.services.position_facts import market_reference_context
        risk_input_r1 += '\n\n' + market_reference_context(market_reference)
    quant_agent_r1 = _create_agent(
        build_quant_prompt(asset, "opening"), search_enabled=False,
        role="quant", asset=sym, round_label="opening",
    )
    risk_agent_r1 = _create_agent(
        build_risk_officer_prompt(asset, "opening"), search_enabled=False,
        role="risk", asset=sym, round_label="opening",
    )
    quant_r1, risk_r1 = _parallel_ask([
        (quant_agent_r1, quant_input_r1),
        (risk_agent_r1, risk_input_r1),
    ])
    for role,text in (("quant",quant_r1),("risk",risk_r1)):record_worker(role,"opening",text)
    report.quant_view=quant_r1;report.risk_view=risk_r1
    aborted=provider_abort()
    if aborted:return aborted
    # SENTINEL 覆写：portfolio_summary 字面给了集中度数字，LLM 仍偶发 hallucinate
    # (2026-05-20 某持仓真实 33.6% 被编成 70.2%)。这里强制改回真值。
    _true_conc = _extract_concentration_from_summary(portfolio_summary, sym)
    risk_r1 = _override_concentration_in_risk_output(risk_r1, _true_conc)
    risk_r1 = _strip_concentration_if_lens_off(risk_r1)
    quant_history.append(quant_r1)
    risk_history.append(risk_r1)
    report.quant_view = quant_r1
    report.risk_view = risk_r1
    emit("round_1_done",
         round=1,
         quant_preview=quant_r1[:240],
         risk_preview=risk_r1[:240],
         quant_signal=_extract_signal_strength(quant_r1),
         risk_signal=_extract_signal_strength(risk_r1))

    # ===== Round 2..N: cross-challenge（每轮内 Quant + Risk 并行）=====
    converged = False
    final_round = 1
    for round_idx in range(2, max(2, max_debate_rounds + 1)):
        emit(f"round_{round_idx}_start", round=round_idx, mode="cross_challenge")

        quant_debate = _format_debate_history(
            quant_history, [risk_market_handoff(text, market_data) for text in risk_history],
        )

        quant_input_rN = (
            quant_input_r1 + "\n\n"
            + f"# 现在是第 {round_idx} 轮 cross-challenge（最多 {max_debate_rounds} 轮）\n\n"
            + quant_debate
            + "\n\n# 任务\n"
            + "请结合你此前的判断和 Risk 对公开市场证据的质询，调整或维持 SIGNAL/STRENGTH。"
            + "先核对上方原始输入。改判须说明新增证据、纠错或分析期限变化；历史分组统计不能单独消除当前风险。"
            + "如果你认为意见已经稳定，重申当前判断即可。"
        )
        risk_input_rN = risk_rebuttal_context(risk_input_r1,quant_history,risk_history,
            round_idx=round_idx,max_rounds=max_debate_rounds)

        quant_agent_rN = _create_agent(
            build_quant_prompt(asset, "rebuttal"), search_enabled=False,
            temperature=0.2,
            role="quant", asset=sym, round_label=f"round_{round_idx}",
        )
        risk_agent_rN = _create_agent(
            build_risk_officer_prompt(asset, "rebuttal"), search_enabled=False,
            temperature=0.2,
            role="risk", asset=sym, round_label=f"round_{round_idx}",
        )
        quant_rN, risk_rN = _parallel_ask([
            (quant_agent_rN, quant_input_rN),
            (risk_agent_rN, risk_input_rN),
        ])
        for role,text in (("quant",quant_rN),("risk",risk_rN)):record_worker(role,f"round_{round_idx}",text)
        report.quant_adjusted=quant_rN;report.risk_adjusted=risk_rN
        aborted=provider_abort()
        if aborted:return aborted
        # SENTINEL 覆写：Round 2+ 同样保护，防 LLM 在 rebuttal 里又编出新的集中度
        risk_rN = _override_concentration_in_risk_output(risk_rN, _true_conc)
        risk_rN = _strip_concentration_if_lens_off(risk_rN)
        quant_history.append(quant_rN)
        risk_history.append(risk_rN)
        final_round = round_idx
        emit(f"round_{round_idx}_done",
             round=round_idx,
             quant_preview=quant_rN[:240],
             risk_preview=risk_rN[:240],
             quant_signal=_extract_signal_strength(quant_rN),
             risk_signal=_extract_signal_strength(risk_rN))

        # 检查收敛（至少需要 2 轮才能比较）
        if _check_convergence(quant_history, risk_history):
            converged = True
            emit("converged", at_round=round_idx)
            break

    # 兼容 report 旧字段（CIO 看的 brief 用最后一轮）
    if len(quant_history) > 1:
        report.quant_adjusted = quant_history[-1]
    if len(risk_history) > 1:
        report.risk_adjusted = risk_history[-1]

    # ===== CIO 综合所有 =====
    emit("cio_start", asset=sym)
    # Final synthesis and verification need their own reasoning; analyst output
    # is not proof that the final call already reasoned. Keep the legacy explicit
    # 0/1 override visible, and record the actual API controls.
    from openinvest.utils.llm import committee_role_thinking
    _cio_thinking = committee_role_thinking("cio")
    # P1: CIO 走 DeepSeek JSON Output 结构化裁决，替正则解析（治 TRIM 负号等一类 bug）。
    # JSON and DeepSeek thinking are compatible; enabling reasoning must not
    # silently switch the financial proposal back to a less strict text parser.
    from openinvest.utils.llm import supports_json_output
    _want_json = supports_json_output()
    cio_agent = _create_agent(
        build_cio_prompt(asset, json_mode=_want_json), search_enabled=False, temperature=0.1,
        role="cio", asset=sym, round_label="cio", enable_thinking=_cio_thinking,
        response_format=({"type": "json_object"} if _want_json else None),
    )
    # CIO 看完整辩论历史（不只是最后一轮），让它能识别 agent 是否在讨论中漂移
    cio_brief = report.to_cio_brief()
    cio_brief+="\n\n"+constraint_context
    market_inputs = {'market_data': market_data, 'macro_data': source_macro_data, 'event_brief': source_event_brief,
                     'market_reference': market_reference, 'native_bank_quote': (input_health or {}).get('native_bank_quote'),
                     'analysis_as_of': report.analysis_as_of, 'symbol': sym, 'low_price': (input_health or {}).get("low_price")}
    from openinvest.core.committee.evidence import allocation_review
    if comparison := allocation_review(sym, market_inputs["low_price"], research_view):
        cio_brief += "\nALLOCATION_REVIEW_JSON: " + json.dumps(comparison, ensure_ascii=False)
    citation_sources = market_citation_catalog(market_inputs)
    cio_brief += market_citation_prompt(citation_sources)
    if named_gold_close is not None:
        from openinvest.services.gold_named_review import CIO_INSTRUCTIONS
        cio_brief += "\n\n" + CIO_INSTRUCTIONS
    if forecast_evaluation:
        cio_brief += (
            "\n\n=== REGISTERED FORECAST TARGET ===\n"
            "If assessing this registered market direction, copy `target` exactly to the optional "
            "`market_assessment.forecast_target` field (inside MARKET_ASSESSMENT_JSON for text output). "
            "The target is the given market anchor to the close after the named number of sessions. "
            "Assess that exact feed, currency, unit and horizon. Use `unknown` when evidence is insufficient. "
            "Bind only the terminal_return event for this exact price and horizon. An uncertain or unknown answer can bind the question. "
            "Keep first-touch conditions and cost-inclusive break-even events separate. This target grants no trade authority.\n"
            + json.dumps(forecast_evaluation, ensure_ascii=False, sort_keys=True)
        )
    if len(quant_history) > 1:
        cio_brief += (
            "\n\n=== 完整辩论历史（含所有 cross-challenge 轮）===\n"
            + _format_debate_history(quant_history, risk_history)
        )
        cio_brief += (
            f"\n\n=== 辩论元信息 ===\n"
            f"实际跑了 {final_round} 轮，"
            f"{'已收敛（连续 2 轮意见稳定）' if converged else '未收敛（达到上限）'}。"
        )
    if reentry_reference:
        cio_brief += f"\n\n=== 卖出后路径 / 买回点参考 ===\n{historical_reference_context(reentry_reference,qualification=historical_qualification)}"
    report.cio_memo = _ask(cio_agent, cio_brief)
    report.cio_attempts.append(report.cio_memo)
    report.cio_raw_response=report.cio_memo
    cio_call=record_worker("cio","cio",report.cio_memo)
    aborted=provider_abort()
    if aborted:return aborted

    # Compatibility fallback applies only to an available provider reply.
    # A billed truncated, empty or failed output must not trigger another paid
    # synthesis under the disguise of a JSON-format fallback.
    cio_fields: Optional[Dict[str, Any]] = None
    duplicate_cio_json=False
    from openinvest.core.committee.cio_parse import strict_cio_json,DuplicateCioJSONField
    if _want_json:
        try:
            cio_fields = strict_cio_json(report.cio_memo)
            if not isinstance(cio_fields, dict):
                cio_fields = None
        except DuplicateCioJSONField:
            duplicate_cio_json=True
            cio_fields=None
            report.cio_memo=""
        except (ValueError, TypeError):
            cio_fields = None
        if cio_fields is None and not duplicate_cio_json and (not worker_output_status(report.cio_memo)["unavailable"] or cio_call.get("reason")=="response_format_rejected"):
            log.warning("CIO JSON Output 未拿到合法 JSON（provider 不支持？）→ 优雅回退文本模式重问")
            cio_agent = _create_agent(
                build_cio_prompt(asset, json_mode=False), search_enabled=False, temperature=0.1,
                role="cio", asset=sym, round_label="cio", enable_thinking=_cio_thinking,
            )
            report.cio_memo = _ask(cio_agent, cio_brief)
            report.cio_attempts.append(report.cio_memo)
            report.cio_raw_response=report.cio_memo
            cio_call["used"]=False
            record_worker("cio","cio_text_fallback",report.cio_memo)
            aborted=provider_abort()
            if aborted:return aborted
        elif cio_fields is not None:
            # prose 保住：GUI/transcript 展示 memo 字段（缺失则留原始 JSON 文本）
            _memo = cio_fields.get("memo")
            if isinstance(_memo, str) and _memo.strip():
                report.cio_memo = _memo
            else:
                # The original wire is audit evidence, not a qualitative report.
                report.cio_memo = "已生成结构化市场意见；原始 JSON 已封存供审计。"
    emit("cio_done",
         memo_preview=report.cio_memo[:240])

    report.cio_model_memo=report.cio_memo
    cio_parsed = parse_cio_memo(
        report.cio_memo,
        fields=cio_fields,
        worker_brief=cio_brief,
        unavailable_workers=sorted({call["role"] for call in worker_calls if call.get("used",True) and call["unavailable"]}),
        current_price=current_price,
        # risk_profile / 快崩防御 后处理输入：regime 标签来自确定性 regime_brief
        # 首行；防御 = VIX 哨兵（市场级, sentiment_brief）OR ATR 腿（资产级, 调用方算好）
        regime=regime_label_from_text(regime_brief),
        defense_flag_on=(
            "INDEP_DEFENSE_FLAG: on" in sentiment_brief or atr_defense_on
        ),
        # 黄金分批 DCA 闸（service 层算好的本批放行/暂拦；非黄金/未启用为 None=旧全拦）
        defense_dca=defense_dca,
        alloc_ceiling=alloc_ceiling(),
        single_invest_cap=single_invest_cap,
    )
    cio_parsed["alloc_currency"] = base_currency()
    from openinvest.core.committee.scenarios import validate_scenarios,apply_scenario_validation,proposed_scenarios,render_scenarios
    scenario_check=validate_scenarios(position_facts,proposed_scenarios(cio_parsed),memo=report.cio_memo,
        context_id=(input_health or {}).get('context_id'),fields=cio_parsed.get('_raw_proposal'),market_reference=market_reference,
        market_sources=citation_sources, analysis_as_of=cutoff)
    if duplicate_cio_json:
        scenario_check['errors'].append({'code':'duplicate_cio_json_key'})
        scenario_check['status']='invalid'
    apply_scenario_validation(cio_parsed,scenario_check)
    from openinvest.core.evaluation_protocol import retain_bound_forecast_target
    retain_bound_forecast_target(cio_parsed, forecast_evaluation)

    from openinvest.core.committee.reasoning_quality import make_request,proposal_sources,apply_review
    from openinvest.services.reasoning_review import review_once
    from openinvest.utils.llm import get_llm_config_safe
    analyst_sections = {"MACRO": macro_view}
    for round_number, (quant, risk) in enumerate(zip(quant_history, risk_history, strict=True), start=1):
        analyst_sections[f"QUANT_R{round_number}"] = quant
        analyst_sections[f"RISK_R{round_number}"] = risk
    request=make_request(sources=proposal_sources({**market_inputs,
        "regime_brief":regime_brief,"portfolio_summary":portfolio_summary,
        "path_reference":reentry_reference,"valuation_brief":valuation_brief,"sentiment_brief":sentiment_brief,
        "single_invest_cap":single_invest_cap,"execution_constraint_facts":execution_constraint_facts,
        "historical_qualification":historical_qualification,"position_facts":position_facts,
        "forecast_evaluation":forecast_evaluation, "named_gold_close":named_gold_close,
        "research_view": research_view, "news_reaction": news_reaction,
        "context_id":(input_health or {}).get("context_id")},
        analyst_sections),
        proposal={"fields":cio_parsed.get("_raw_proposal") or {},"memo":report.cio_memo,"wire":report.cio_raw_response},
        model=get_llm_config_safe()[2])
    report.reasoning_review=review_once(request,memory_root=verification_memory_root,agent_factory=_create_agent,
                                       ask=_ask,asset=sym,backend_allowed=True)
    apply_review(cio_parsed,report.reasoning_review)
    # Sanity 6 钳过金额 → memo 末尾留一句人话（transcript / 邮件 / CLI 渲染的都是 memo）
    _cap_note = single_invest_cap_note(cio_parsed)
    if _cap_note:
        report.cio_memo = f"{report.cio_memo.rstrip()}\n\n⚠️ {_cap_note}"

    from openinvest.utils.llm import get_llm_config_safe
    debate_meta = {
        "max_rounds": max_debate_rounds,
        "final_round": final_round,
        "converged": converged,
        "quant_history": quant_history,
        "risk_history": risk_history,
        # Input Health 块用：哪个模型、CIO 走没走 JSON 输出（文本回退 = 多一次重问）。
        # model 取的是写盘时刻的全局配置；_create_agent 目前没有按调用覆盖模型的入口，
        # 真加了要改成从 agent 实例读（CR #431 建议 5）。
        "model": get_llm_config_safe()[2],
        "cio_json_mode": bool(_want_json and cio_fields is not None),
        "worker_calls":worker_calls,
        "worker_outputs":worker_outputs,
    }
    return finish(cio_parsed, debate_meta)


__all__ = [
    "CommitteeReport",
    "_extract_signal_strength",
    "_SIGNAL_RE",
    "_STRENGTH_RE",
    "_check_convergence",
    "_format_debate_history",
    "run_committee",
]
