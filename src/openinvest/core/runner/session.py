"""session — 单资产端到端 + 三路径单一 orchestrator（从 committee_runner.py 拆分，逻辑不变）。"""
from __future__ import annotations

import logging
from contextvars import copy_context
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from openinvest.core.committee import (
    run_committee,
    run_macro_view,
)
from openinvest.core.committee.evidence import jawz_context, research_for_symbol
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.core.regime import classify_regime, format_regime_brief
from openinvest.core.regime_probability import (
    RegimeProbability,
    build_probability_table_from_ohlc,
    get_regime_probability,
)
from openinvest.utils.advisory import is_advisory_mode
from openinvest.utils.live_sources import is_replay, isolate_replay
from openinvest.utils.base_currency import single_invest_cap
from openinvest.utils.symbols import symbol_format_hint
from openinvest.utils.exchange_fee import (
    analyze_multi_timeframe, get_history_data, get_macro_data,
)
from openinvest.utils.market_metrics import METRICS_PERIOD, compute_metrics
from openinvest.utils.market_transport import MARKET_TRANSPORT_ERRORS

log = logging.getLogger(__name__)

from openinvest.core.runner.event_brief import _get_event_store, _resolve_event_brief, build_event_brief, resolve_event_brief_multi
from openinvest.core.runner.loaders import (
    _build_default_portfolio_summary, add_bank_entry_brief, add_bank_plan_trigger_evidence, add_gold_reference_history,
    add_jd_gold_market_quote, add_named_gold_close, add_private_bank_cost_review, append_event_stance_line,
    add_news_reaction, has_bound_event_signals, load_committee_history, load_committee_research, load_intel_bundle, load_named_gold_close,
    load_market_reference, load_position_facts, load_prior_insights, load_sentiment_brief, load_valuation_brief,
)
from openinvest.core.runner.intervention import _extract_regime_label, _save_path_snapshot, gold_defense_dca_plan, record_intervention
from openinvest.services.analysis_targets import committee_target
from openinvest.services.symbol_map import resolve_cn_code

PORTFOLIO_SUMMARY_STUB_MARKER = "portfolio_summary 完整版构建失败"  # loaders._build_default_portfolio_summary 兜底文案


def build_input_health_facts(
    df: Any, *, event_brief: str, sentiment_brief: str, valuation_brief: str,
    prior_insights: str, reentry_reference: str, prob_hint: Any,
    portfolio_summary: str,
) -> Dict[str, Any]:
    """资产级输入健康位（纯函数）：行情是否存在、最后一根、刷新状态和空输入。

    只记事实：`empty_inputs` 列出为空的输入名，不下"降级"判断（估值对黄金本就为空）。
    """
    facts: Dict[str, Any] = {"has_df": df is not None and not df.empty}
    last_bar = df.index[-1] if facts["has_df"] else None
    date = getattr(last_bar, "date", None)
    facts["price_last_bar"] = str(date()) if callable(date) else None
    attrs = getattr(df, "attrs", {})
    facts["price_fetch_failed"] = bool(attrs.get("yf_fetch_failed", False))
    facts["market_source_observation"] = attrs.get("source_observation")
    empty = [name for name, val in (
        ("event_brief", event_brief), ("sentiment_brief", sentiment_brief),
        ("valuation_brief", valuation_brief), ("prior_insights", prior_insights),
        ("reentry_reference", reentry_reference),
    ) if not val]
    if prob_hint is None:
        empty.append("prob_hint")
    if not portfolio_summary or PORTFOLIO_SUMMARY_STUB_MARKER in portfolio_summary:
        empty.append("portfolio_summary")
    facts["empty_inputs"] = empty
    return facts


def no_data_error(symbol: str, *, requested_symbol: Optional[str] = None) -> str:
    """「无 X 行情数据」；X 是没带后缀/前缀的六位代码时顺带教调用方怎么写全——
    群聊里 agent 传裸 110011 拿到这句就放弃了，带上格式它能自己改对重试。"""
    return f"无 {symbol} 行情数据" + symbol_format_hint(requested_symbol or symbol)


def _macro_role_input(macro_data, health: dict, *, live: bool) -> str:
    """Keep native checks/citations independent of optional role evidence."""
    from openinvest.services.jawz import current_macro_summary
    from openinvest.utils.exchange_fee import macro_input_health

    health["macro_input_health"] = macro_input_health(macro_data)
    health["macro_input_snapshot"] = str(macro_data)
    health["macro_data_empty"] = health["macro_input_health"]["valid"] is False
    dashboard = current_macro_summary() if live else None
    if dashboard is not None:
        health["jawz_dashboard"] = dashboard
    return str(macro_data) + jawz_context(dashboard)


@isolate_replay
def run_committee_for_symbol(
    symbol: str,
    *,
    max_debate_rounds: int = 4,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    shared_macro_view: Optional[str] = None,
    event_brief: Optional[str] = None,
    portfolio_summary_override: Optional[str] = None,
    prior_insights_override: Optional[str] = None,
    sentiment_brief: Optional[str] = None,
    valuation_brief_override: Optional[str] = None,
    probability_table: Optional[Dict[tuple, RegimeProbability]] = None,
    shared_input_health: Optional[Dict[str, Any]] = None,
    before_model: Optional[Callable[[], None]] = None,
    forecast_request: Optional[Dict[str, Any]] = None,
    _resolved_research: dict | None = None,
    _event_as_of: datetime | None = None,
    intel_mode_override: Optional[str] = None,
) -> Dict[str, Any]:
    """端到端跑单资产 committee

    准备数据 → macro view（如果没传共享版） → multi-round Quant/Risk 辩论 → CIO → 持久化

    Args:
        before_model: 可选的绑定请求校验。准备之后、模型调用开始前执行，异常会阻止调用。
        forecast_request: 可选的已登记前瞻预测及独立锚点，仅供本地研究入口。
        shared_macro_view: 多资产场景下传共享 macro，避免每个资产都跑一次浪费 token
        event_brief: 事件层 RAG 召回的盘中事件上下文（结构化文本）。None / "" 都
            等价于"不召回 / 不注入"。caller 显式传则 override 内部默认召回。
            受 env INVEST_EVENT_RAG_ENABLED 总开关控制（默认 false）。
        portfolio_summary_override: 给 cron daily_report 用——它拼了含 total_assets_cny
            + data_warnings 的完整版 portfolio_summary，需要让 Risk Officer 看见。
            None → 用内部精简版（默认）。
        prior_insights_override: shared loader 结果 override。None → 内部调
            load_prior_insights(asset, pm)（修复 2026-05-16 漂移：service layer
            过去从不读 insights，导致 Web/GUI 路径 LLM 看不到 Dreaming）。
        sentiment_brief: 市场情绪表盘（VIX 分位 + CNN）。市场级跨资产相同，session
            一次性算好传进来；None → 内部调 load_sentiment_brief() fallback。
        valuation_brief_override: 估值（仅权益类）。per-asset，None → 内部调
            load_valuation_brief(symbol, price_quantile_2y)。
        shared_input_health: session 层才知道的市场级健康位（macro_data_empty 等），
            与本函数算的资产级健康位合并后经 run_committee(input_health=) 写进 transcript。
    """
    def emit(phase: str, **extra: Any) -> None:
        if progress_callback is None:
            return
        try:
            # asset 字段方便多资产 progress 区分
            progress_callback({"phase": phase, "asset": symbol, **extra})
        except Exception as e:  # noqa: BLE001
            log.warning(f"progress emit fail: {e}")

    emit("preparing", symbol=symbol)

    # 1. 拉 strategy 找 target（顾问模式跳过持仓校验）
    requested_symbol = symbol
    _advisory = is_advisory_mode()
    from openinvest.core.decision_evidence import preparation_state, utc_now
    from openinvest.core.memory_store import MemoryStore
    prepared_state = None if _advisory else preparation_state(MemoryStore().root)
    pm = PortfolioManager()
    if _advisory:
        symbol = resolve_cn_code(symbol)  # 群聊/顾问里常是裸 6 位代码（110011 → FUND:110011）
        target = {"symbol": symbol, "display_name": symbol, "channel": ""}
    else:
        target, symbol = committee_target(pm, symbol)
        if target is None:
            msg = f"asset {symbol} not in strategy.target_assets" + symbol_format_hint(symbol)
            emit("error", reason=msg)
            return {"error": msg}

    forecast_evaluation = None
    if forecast_request is not None:
        from openinvest.core.decision_evidence import code_version
        from openinvest.core.evaluation_protocol import prepare_forecast_evaluation
        from openinvest.utils.llm import get_llm_config_safe

        if _advisory:
            raise ValueError("forecast evaluation requires a sealed local decision")
        forecast_evaluation = prepare_forecast_evaluation(
            pm.store.data_root, symbol, get_llm_config_safe()[2] or "unknown", code_version(),
            forecast_request, utc_now(),
        )

    # 2. 行情 + 指标 + regime
    try:
        df = load_committee_history(symbol, METRICS_PERIOD, pm.store, fetch=get_history_data)
    except MARKET_TRANSPORT_ERRORS as error:
        failure = type(error).__name__
        log.warning("market history unavailable", extra={"symbol": symbol, "error_type": failure})
        reason = f"行情拉取失败: {failure}"
        emit("error", reason=reason)
        return {"error": reason, "status": "market_data_unavailable"}
    if df is None or df.empty:
        if df is not None and df.attrs.get("native_bank_tape_unavailable"):
            msg = "native_bank_tape_unavailable: approved same-bank bid/ask observations are required"
        else:
            msg = no_data_error(symbol, requested_symbol=requested_symbol)
        emit("error", reason=msg)
        return {"error": msg}

    metrics = compute_metrics(df)
    market_data = analyze_multi_timeframe(
        df, f"{target.get('display_name', symbol)} ({symbol})",
    )
    market_data = add_bank_entry_brief(market_data, df)
    # P1-2: 传 symbol 让 regime 用 per-asset 阈值（黄金/纳指/加密各异）
    # 2026-05-31: STRATEGY_HINT 不再给人写方向预设，改成中性引用该 regime 的 OHLC
    # 概率口径（中位 forward return / 跌破现价概率 / n）。先算好概率口径传进去，
    # 让 Quant 基于数据判断方向，不是凭空判断。读失败 graceful 退化无数字中性版。
    _classification = classify_regime(metrics, symbol=symbol)
    _regime_for_hint = _classification["regime"]
    # 独立快崩防御 ATR 腿（资产级，通用口径）：波动突变比 = 当日 ATR% / 自身
    # 近 1 年滚动中位，≥ sentiment.atr_defense_spike_ratio（默认 2.0=翻倍）触发。
    # 尺度无关（任何资产自校准，无 per-asset magic number），与 crash 分类完全
    # 解耦，且不等 30d 回撤确认——crash 锁永不触发的根因就是慢腿拖死快腿。
    # VIX 腿（市场级）在 sentiment_brief（INDEP_DEFENSE_FLAG），run_committee 里 OR。
    from openinvest.core.config import load_config as _load_config
    _spike = metrics.get("atr_spike_ratio")
    _spike_min = _load_config().sentiment.atr_defense_spike_ratio
    atr_defense_on = bool(_spike is not None and _spike >= _spike_min)
    if atr_defense_on:
        emit("atr_defense_on", atr_spike_ratio=_spike, threshold=_spike_min)
    _prob_hint = None
    try:
        from openinvest.core.regime_probability import get_regime_forward_summary
        _prob_hint = get_regime_forward_summary(
            symbol, _regime_for_hint, metrics.get("current_price"),
        )
    except Exception as e:  # noqa: BLE001  概率口径读失败不阻断委员会
        log.warning(f"regime forward summary 取失败，STRATEGY_HINT 退化无数字版: {e}")
    regime_brief = format_regime_brief(metrics, symbol=symbol, prob_hint=_prob_hint)
    emit("data_ready", regime_brief=regime_brief[:240])

    # 3. 事件 RAG 召回（事件层第二条腿；env feature flag 默认关）
    # 非 legacy intel 模式下（消融开关 = none / radar_only / kb_only / kb_and_radar），
    # 抑制旧 event_brief，除非 caller 显式传入 event_brief 参数。
    from openinvest.core.config import load_config as _load_cfg
    _effective_intel_mode = str(
        intel_mode_override if intel_mode_override is not None else _load_cfg().intel.mode or "legacy"
    ).strip().lower()
    if _effective_intel_mode == "none" and event_brief is None:
        effective_event_brief = ""
    elif _effective_intel_mode != "legacy" and event_brief is None:
        candidate_brief = _resolve_event_brief(symbol, None)
        effective_event_brief = candidate_brief if has_bound_event_signals(candidate_brief) else ""
    else:
        effective_event_brief = _resolve_event_brief(symbol, event_brief)
    if effective_event_brief:
        emit("event_brief_loaded", event_brief_preview=effective_event_brief[:240])

    intel_bundle = load_intel_bundle(
        symbol,
        mode=_effective_intel_mode,
        as_of=_event_as_of,
        pm=pm,
    )

    # 4. Macro view —— 共享版优先（多资产 orchestrator 已经跑过一次）
    input_health: Dict[str, Any] = dict(shared_input_health or {})
    if shared_macro_view is None or is_replay():
        input_health.pop("jawz_dashboard", None)
    input_health["intel_mode"] = intel_bundle["mode"]
    input_health["kb_doc_ids"] = list(intel_bundle["kb_doc_ids"])
    input_health["radar_topic_ids"] = list(intel_bundle["radar_topic_ids"])
    if intel_bundle.get("degraded"):
        input_health["intel_degraded"] = True
        input_health["intel_error"] = intel_bundle.get("error")
    from openinvest.core.committee.evidence import low_price_evidence
    input_health["low_price"] = low_price_evidence(metrics.get("price_quantile_2y"), df.attrs.get("source_observation"))
    if shared_macro_view is not None:
        macro_view = shared_macro_view
        emit("macro_done", macro_preview=macro_view[:240], shared=True)
    else:
        emit("macro_start")
        try:
            macro_data = get_macro_data()
        except Exception as e:  # noqa: BLE001
            log.warning(f"get_macro_data 失败: {e}")
            macro_data = {}
        role_input = _macro_role_input(macro_data, input_health, live=_event_as_of is None)
        if before_model is not None:
            before_model()
        macro_intel = intel_bundle["roles"].get("macro", "")
        macro_view = run_macro_view(
            role_input,
            event_brief=effective_event_brief,
            analysis_as_of=datetime.now(timezone.utc).isoformat(),
            **({"intel_brief": macro_intel} if macro_intel else {}),
        )
        emit("macro_done", macro_preview=macro_view[:240])

    # 5.1. Portfolio summary
    # 2026-05-19 修复 Direct 路径集中度漂移：之前 service layer 自拼简化版
    # （只 4 行: 风险/CNY/AUD/目标资产单位），没有总资产、没有所有持仓、没有集中度
    # 数字，Risk Officer 自己算集中度连续 6 天错算（某持仓真实 33.4% → LLM 算成
    # 81.6%）。现在默认走 utils.portfolio_summary.portfolio_summary_text 拼完整版
    # （含每个 asset 的 concentration_pct + 总资产 + 浮盈），与 cron / Coordinator
    # 路径对齐。caller override 仍优先（cron daily_report 已经自己拼好了 +
    # data_warnings）。
    if portfolio_summary_override is not None:
        portfolio_summary = portfolio_summary_override
    elif _advisory:
        portfolio_summary = "💰 顾问模式：无真实持仓数据。分析结果不包含用户持仓上下文。"
    else:
        portfolio_summary = _build_default_portfolio_summary(pm)

    # 5.6. Prior insights / Dreaming long-term 行为模式（修复 2026-05-16 漂移:
    # service layer 之前从不读 insights, Web/GUI 路径的 LLM 永远看不到长期模式）
    # 顾问模式必须 stub 空——Dreaming insights 是基于真实持仓/交易行为提炼的长期
    # 模式，读出来就等于把真实持仓信息间接喂进群聊查询的委员会 prompt。
    if prior_insights_override is not None:
        prior_insights = prior_insights_override
    elif _advisory or _effective_intel_mode != "legacy":
        prior_insights = ""
    else:
        prior_insights = load_prior_insights(target, pm)
    if prior_insights:
        emit("prior_insights_loaded", preview=prior_insights[:240])

    # 5.7. 卖出后路径 / 买回点参考（给 CIO 出 TRIM 时填 REENTRY_PRICE 的数据依据）
    # current_price 同时给 parse_cio_memo 的 Sanity check 5 做"买回点必须低于现价"校验
    current_price = metrics.get("current_price")
    regime_label = _extract_regime_label(regime_brief)
    reentry_reference = ""
    path_profile = None   # 结构化路径预测快照（path_review 事后校验用）
    try:
        from openinvest.core.regime_probability import build_reentry_reference, convert_ccy_for
        # 币种自适应（ADR-021）：持仓以非报价币种计价（如 GC=F 报 USD、浙商积存金记 CNY）
        # → path-profile 用汇率卷积合成持仓币种下行口径，避免 USD 口径低估 CNY 持有者风险。
        # 顾问模式没有真实持仓可言，跳过查询——不读 pm.holdings，退回本币口径。
        try:
            if _advisory:
                _convert_ccy = None
            else:
                _holding = pm.holdings.find(symbol)
                _convert_ccy = convert_ccy_for(symbol, (_holding or {}).get("cost_currency"))
        except Exception:  # noqa: BLE001  持仓币种取不到 → 退回本币口径，不影响 reentry 主体
            _convert_ccy = None
        reentry_reference, path_profile = build_reentry_reference(
            symbol, regime_label, current_price, convert_ccy=_convert_ccy,
        )
        if reentry_reference:
            emit("reentry_reference_loaded", asset=symbol, regime=regime_label)
    except Exception as e:  # noqa: BLE001  概率表读失败不能阻断委员会
        log.warning(f"reentry reference 构建失败 graceful 退化空: {e}")

    historical_audit={"regime_brief":regime_brief,"path_reference":reentry_reference,"path_profile":path_profile}
    from openinvest.core.committee.evidence import historical_reference_context
    if _advisory:
        historical_qualification={"forecast_use_allowed":False,"reason":"private_model_approval_not_used_in_advisory"}
        regime_brief=historical_reference_context(regime_brief,kind="regime")
        reentry_reference=historical_reference_context(reentry_reference)
    else:
        from openinvest.services.historical_evidence import project
        regime_brief,reentry_reference,historical_qualification=project(regime_brief,reentry_reference,data_root=pm.store.data_root)
    input_health["historical_forecast_qualification"]=historical_qualification
    if path_profile is not None:path_profile={**path_profile,"forecast_qualification":historical_qualification}

    # 5.8. 确定性事实块（对齐 TradingAgents 维度，非投票 agent）
    # 情绪表盘：市场级，session 已算好就 override；否则 per-asset fallback
    if sentiment_brief is not None:
        effective_sentiment_brief = sentiment_brief
    else:
        effective_sentiment_brief = load_sentiment_brief(effective_event_brief)
    # per-asset 净情绪行：从该资产视角过滤 event_brief（头行 [syms] 含本 symbol），
    # 只改本地副本——session 共享的市场级 sentiment_brief 不变（与 valuation 的
    # 市场级/资产级分工同构）。仅基座非空才附加（守"VIX 拿不到整块降级"红线）。
    # 标的来自本函数 symbol 参数（← strategy.target_assets 动态解析），无硬编码。
    # 与 Coordinator（prepare_committee_brief）共用 loaders.append_event_stance_line。
    effective_sentiment_brief = append_event_stance_line(
        effective_sentiment_brief, effective_event_brief, symbol,
        tracks=target.get("tracks"),  # issue #26: 用户可选声明追踪的指数
    )
    if effective_sentiment_brief:
        emit("sentiment_brief_loaded", preview=effective_sentiment_brief[:240])
    # 估值：per-asset，仅权益类出（黄金/商品走 Macro 货币因素返 ""）
    if valuation_brief_override is not None:
        effective_valuation_brief = valuation_brief_override
    else:
        effective_valuation_brief = load_valuation_brief(
            symbol, metrics.get("price_quantile_2y"),
        )
    if effective_valuation_brief:
        emit("valuation_brief_loaded", preview=effective_valuation_brief[:240])

    # 5.9. 黄金防御分批 DCA 闸（2026-06-13 裁决）：仅黄金(symbol==GC=F)且配置开启时算。
    # 防御触发时把"全拦黄金买入"改成"放行一批 or 按 spacing/quota 暂拦"——尊重黄金
    # 中位右偏(典型涨不该禁)，用时间分散吃厚左尾(挤兑坑)。两条腿(VIX/ATR)已在
    # run_committee 里 OR 成单 defense_flag_on，故只算一份合成计划（非各腿独立分批，
    # 否则会叠成 1/9）。非黄金/未启用 → defense_dca=None → 旧全拦行为。
    # 配置重读 / graceful 退回全拦 在共用入口里（#234-5：Coordinator save 同调这一份）。
    defense_dca = gold_defense_dca_plan(symbol, target, df.index)
    if defense_dca is not None:
        emit("gold_defense_dca_gate", asset=symbol, **defense_dca)

    # 5.95. 输入健康位（事实不判断）：哪些输入为空、行情最后一根是哪天、这次刷新成没成。
    # 约 20 条 graceful "退化空串"路径过去在 transcript 里不留痕，verdict_review 分不出
    # "残缺输入上做的裁决"——现在随 transcript 落 Input Health 块（persist 再补 worker /
    # 改写标记）。valuation 对黄金本就为空，这里只记事实，算不算降级由复盘层决定。
    input_health.update(build_input_health_facts(
        df, event_brief=effective_event_brief, sentiment_brief=effective_sentiment_brief,
        valuation_brief=effective_valuation_brief, prior_insights=prior_insights,
        reentry_reference=reentry_reference, prob_hint=_prob_hint,
        portfolio_summary=portfolio_summary,
    ))
    market_reference = load_market_reference(symbol, df, current_price)
    research = research_for_symbol(_resolved_research, symbol)
    market_data, news_reaction = add_news_reaction(
        market_data, symbol, df, effective_event_brief, research, _event_as_of or utc_now(),
    )
    position_facts = None
    named_gold_close = None
    if not _advisory:
        from openinvest.services.ledger_evidence import account_source_status
        input_health.update(ledger_evidence=account_source_status(pm),target_symbol=symbol)
        position_facts = load_position_facts(symbol, pm, input_health['ledger_evidence'], df, current_price)
        from openinvest.services.review_plans import plan_brief, observe_prepared_market
        named_gold_close = load_named_gold_close(target, position_facts)
        if named_gold_close is None:
            observe_prepared_market(pm.store, symbol, df)
        else:
            observe_prepared_market(pm.store, symbol, df, named_gold_close=named_gold_close)
            market_data = add_named_gold_close(market_data, named_gold_close)
        existing_plans=plan_brief(pm.store, symbol)
        plan_bindings = getattr(existing_plans, 'plan_bindings', [])
        market_data = add_bank_plan_trigger_evidence(market_data, existing_plans)
        market_data = add_gold_reference_history(market_data, symbol, df, pm.store, fetch=get_history_data)
        market_data, jd_gold_quote = add_jd_gold_market_quote(market_data, target, position_facts, pm.store)
        portfolio_summary += existing_plans
        from openinvest.core.decision_evidence import prepare_context, market_snapshot
        from openinvest.services.agent_queue import bind_context_requests
        from openinvest.utils.llm import get_llm_config_safe
        trigger_requests = bind_context_requests(
            pm.store.root, symbol, effective_event_brief, utc_now().isoformat(), source_plan_bindings=plan_bindings,
        )
        portfolio_summary = add_private_bank_cost_review(portfolio_summary, trigger_requests)
        if df.attrs.get("native_bank_quote") is not None:
            input_health["native_bank_quote"] = df.attrs["native_bank_quote"]
        input_health['analysis_as_of'] = utc_now().isoformat()
        context = prepare_context(pm.store.root, symbol, {
            "analysis_as_of": input_health['analysis_as_of'],
            "asset": target, "market_data": market_data, "macro_view": macro_view,
            **({"jd_gold_market_quote": jd_gold_quote} if jd_gold_quote is not None else {}),
            **({"named_gold_close": named_gold_close} if named_gold_close is not None else {}),
            "portfolio_summary": portfolio_summary, "prior_insights": prior_insights,
            "regime_brief": regime_brief, "reentry_reference": reentry_reference,
            "current_price": current_price, "sentiment_brief": effective_sentiment_brief,
            "valuation_brief": effective_valuation_brief, "event_brief": effective_event_brief,
            "input_health": input_health, "defense_dca": defense_dca,
            "ohlcv_snapshot": market_snapshot(df), "low_price": input_health["low_price"],
            "native_bank_tape_id": df.attrs.get("native_bank_tape_id"),
            "native_bank_tape_valid_until": df.attrs.get("native_bank_tape_valid_until"),
            **({"native_bank_holiday_candidate_id": df.attrs["native_bank_holiday_candidate_id"]}
               if "native_bank_holiday_candidate_id" in df.attrs else {}),
            "native_bank_quote": df.attrs.get("native_bank_quote"),
            "native_bank_intraday_quotes": df.attrs.get("native_bank_intraday_quotes"),
            "historical_qualification":historical_qualification,"historical_reference_audit":historical_audit,
            "source_plan_refs":getattr(existing_plans,'plan_refs',[]),
            "source_plan_bindings": plan_bindings,
            "prior_decision_ref":getattr(existing_plans,'prior_decision_ref',None),
            "ledger_evidence":input_health['ledger_evidence'],
            "position_facts":position_facts,
            "market_reference":market_reference,
            "research_view": research,
            **({"news_reaction": news_reaction} if news_reaction else {}),
            **({"forecast_evaluation": forecast_evaluation} if forecast_evaluation else {}),
            "trigger_requests": trigger_requests,
        }, model=get_llm_config_safe()[2] or "unknown", expected_state=prepared_state)
        if research is not None:
            input_health["research_view"] = research
        input_health = {**input_health, "context_id": context["context_id"],
                        "prepared_at": context["prepared_at"], "code_version": context["code_version"],
                        "config_sha256": context["config_sha256"]}
    else:
        position_facts = load_position_facts(symbol, pm, None, df, current_price, advisory=True)
        input_health['analysis_as_of'] = utc_now().isoformat()

    # 6. 跑多轮辩论 + CIO
    # 顾问模式不落 transcript 到真实 memory——群聊问的资产多半不在用户 target_assets
    # 里，落盘会把陌生标的混进用户自己的委员会历史，污染他后续查 history/decisions。
    from openinvest.utils.base_currency import resolve_single_invest_cap
    cap_facts=None if _advisory else resolve_single_invest_cap(target,pm.strategy)
    if before_model is not None:
        before_model()
    _asset_intel = {
        role: txt
        for role in ("quant", "risk", "cio")
        if (txt := intel_bundle["roles"].get(role, ""))
    }
    result = run_committee(
        target,
        market_data=market_data,
        macro_view=macro_view,
        portfolio_summary=portfolio_summary,
        prior_insights=prior_insights,
        regime_brief=regime_brief,
        reentry_reference=reentry_reference,
        current_price=current_price,
        sentiment_brief=effective_sentiment_brief,
        valuation_brief=effective_valuation_brief,
        atr_defense_on=atr_defense_on,
        defense_dca=defense_dca,
        # Sanity 6 输入：用户单次入场上限（顾问模式无真实策略 → 不设限，也不把主人的上限泄进群聊）
        single_invest_cap=0 if _advisory else cap_facts["effective_amount"],
        execution_constraint_facts=cap_facts,
        position_facts=position_facts,
        market_reference=market_reference,
        research_view=research,
        **({"news_reaction": news_reaction} if news_reaction else {}),
        historical_qualification=historical_qualification,
        max_debate_rounds=max_debate_rounds,
        progress_callback=progress_callback,
        persist_to_memory=not _advisory,
        input_health=input_health,
        source_macro_data=input_health.get("macro_input_snapshot", ""),
        source_event_brief=effective_event_brief,
        verification_memory_root=None if _advisory else pm.store.root,
        **({"forecast_evaluation": forecast_evaluation} if forecast_evaluation else {}),
        **({"named_gold_close": named_gold_close} if named_gold_close is not None else {}),
        **({"intel_context": _asset_intel} if _asset_intel else {}),
    )
    # The committee adds worker and validation outcomes to the original input snapshot.
    result.setdefault("input_health", input_health)
    if news_reaction:
        result["news_reaction"] = news_reaction
    if research is not None:
        result["research_view"] = research

    # 路径分布参考随 result 返回——entry（邮件/GUI/CLI）渲染给用户，
    # 与 CIO prompt 里看到的是同一份文本（所见即所得，防口径分叉）。
    # path_profile 是同源结构化数据，给"一句话人话摘要"等确定性渲染用。
    result["path_reference"] = reentry_reference
    result["path_profile"] = path_profile if historical_qualification.get("forecast_use_allowed") else None

    # 6.5. 路径预测快照落盘（path_review 闭环：90 天后回看实际路径 vs 预测分布）。
    # graceful：失败不阻断。顾问模式跳过——同 6 的理由，群聊流量不该污染用户自己
    # 的 path_review 命中率统计。
    if path_profile is not None and not _advisory:
        try:
            _save_path_snapshot(
                symbol, regime_label, current_price,
                metrics.get("atr_pct"), path_profile,
            )
            emit("path_snapshot_saved", asset=symbol)
        except Exception as e:  # noqa: BLE001
            log.warning(f"path 快照落盘失败 graceful 跳过: {e}")

    # 6.6. 反事实记账：确定性规则改写了 CIO 裁决 → 落 interventions.jsonl
    # （"如果没拦会怎样"由 jobs/intervention_review.py 事后回填）。
    # 顾问模式跳过：合成的空 target 模板没有真实拦截意义，落账只会污染 discipline 统计。
    # 共用入口（#234-5：Coordinator save 同调这一份）。
    if not _advisory:
        _rec = record_intervention(
            symbol, regime_label, current_price,
            result.get("verdict"), atr_defense_on,
        )
        if _rec is not None:
            emit("intervention_logged", asset=symbol, rule=_rec["rule"])

    # 7. 查概率分布（按 asset×regime，regime 是信号 verdict 是噪声）
    if probability_table is not None and historical_qualification.get("forecast_use_allowed"):
        prob = get_regime_probability(
            symbol, regime_label, table=probability_table,
        )
        if prob is not None:
            result["regime_probability"] = prob
            emit("regime_probability",
                 asset=symbol, regime=regime_label,
                 summary=prob.summary_line())

    return result


# ============================================================================
# 主入口：run_committee_session — 三路径统一架构（防漂移单一可信源）
# ============================================================================
#
# 历史背景（2026-05-16）: openInvest 有三个调用入口（Skill/Web/Cron），都跑同一套
# "投资委员会"，但实现散在三处导致连续 4 次跨 entry 参数漂移事故（wealth_view /
# 邮件 render / event_brief / Gemini prompt）。
#
# 本函数是三路径**共享的单一可信源**：所有"跨资产 macro 共享 / event 多 symbol
# 召回 / prior insights 加载 / 并行 dispatch"逻辑只在这一处实现。
#
# 三个 entry 只负责自己路径独有的事：
#   - Skill: Stage 0 同日 cache 检查、--force flag、最终 JSON 输出、NapCat hint
#   - Web/GUI: task_id 状态机、meta.json 审计、SSE 进度推送
#   - Cron: staleness 熔断、邮件渲染、Gemini 第二意见、Dreaming append_daily
#
# 加新跨 entry 参数时**只改本函数**，三路径自动同步。CLAUDE.md 分层契约段 + 漂移
# 历史表强制此契约。
#
# 测试: tests/test_committee_contract.py:test_run_committee_session_* 守护
# ============================================================================

@isolate_replay
def run_committee_session(
    symbols: Optional[List[str]] = None,
    *,
    max_debate_rounds: int = 4,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    event_brief_override: Optional[str] = None,
    event_ids: Optional[List[str]] = None,
    event_as_of: Optional[datetime] = None,
    research_bundle_ref: dict | None = None,
    research_as_of: datetime | None = None,
    macro_view_override: Optional[str] = None,
    portfolio_summary_override: Optional[str] = None,
    sentiment_brief_override: Optional[str] = None,
    max_workers: int = 4,
    on_asset_error: str = "continue",
    before_model: Optional[Callable[[], None]] = None,
    intel_mode_override: Optional[str] = None,
) -> Dict[str, Any]:
    """跑一次"committee session"——跨资产 macro 共享 + event RAG + 并行 dispatch.

    Args:
        symbols: 要跑的 symbol 列表。None → 读 strategy.target_assets 全部
        max_debate_rounds: Quant/Risk 辩论总轮数上限（含 Round 1），默认 4 = Round 1 + 最多 3 轮 cross-challenge（三路径对齐）
        progress_callback: phase 事件推送（Web SSE 用；Skill/Cron 传 None）
        before_model: 可选的绑定请求校验。共享 Macro 和逐资产分析都在准备后重新校验。
        event_brief_override: 优先级最高的 event_brief 注入。含空串等价"我不要事件"
        event_ids: Web event-trigger 路径用。session 内部翻译成 brief。与 override
            互斥（override 优先）
        event_as_of: issue #196 回测 as-of-D 零前视——只截断 multi_recall 路径（召回
            created_at <= D 的事件；override / event_ids 是 caller 显式指定，不截）。
            同时限定可选研究包的最晚时点。行情 / macro 不按 D 截。
        research_bundle_ref: 端侧缓存的公共投资范围、版本和包哈希。
        research_as_of: 研究参数资格的截止时点，默认跟随 event_as_of 或分析时钟。
        macro_view_override: 测试桩用，跳过 run_macro_view
        portfolio_summary_override: cron daily_report 拼了含 total_assets_cny 的
            完整版，传进来让 Risk Officer 看见。其他路径不传走 service 默认精简版
        max_workers: ThreadPoolExecutor 并发数，默认 4 防 LLM API 限流
        on_asset_error: "continue"（单资产失败不阻断其他）或 "raise"（任一失败抛）

    Returns:
        {
            "symbols": List[str],
            "macro_view": str,
            "event_brief": str,
            "asset_committees": Dict[str, Dict],  # sym → result，或 {"error": str}
            "errors": Dict[str, str],
            "audit": {...},
        }

    Raises:
        RuntimeError: symbols 解析为空 / 全部资产失败 / on_asset_error="raise" 时单资产失败
    """
    from datetime import datetime, timezone

    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def emit(phase: str, **extra: Any) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback({"phase": phase, **extra})
        except Exception as e:  # noqa: BLE001
            log.warning(f"session progress emit fail: {e}")

    # ---- Step 1: 解析 symbols（None / 空 → strategy.target_assets）----
    _advisory = is_advisory_mode()
    research = load_committee_research(research_bundle_ref, as_of=research_as_of, event_as_of=event_as_of)
    pm = PortfolioManager()
    if not symbols:
        if _advisory:
            raise RuntimeError(
                "run_committee_session: advisory mode（INVEST_ADVISORY_MODE=1）"
                " 必须显式传 symbols，无法从 strategy.target_assets 读取"
            )
        symbols = [
            str(a.get("symbol")) for a in pm.strategy.get("target_assets", [])
            if a.get("symbol")
        ]
    if not symbols:
        raise RuntimeError("run_committee_session: 没有可跑的 symbol "
                           "（symbols 参数空 + strategy.target_assets 也空）")
    emit("session_start", symbols=symbols, max_debate_rounds=max_debate_rounds)

    # ---- Step 2: shared event_brief（三选一，严格优先级）----
    event_brief_source: str
    scoped_event_briefs = {}
    scoped_event_errors = {}
    from openinvest.core.config import load_config as _load_cfg
    effective_intel_mode = str(
        intel_mode_override if intel_mode_override is not None else _load_cfg().intel.mode or "legacy"
    ).strip().lower()
    if event_brief_override is not None:
        event_brief = event_brief_override
        event_brief_source = "override"
    elif event_ids:
        # Web event-trigger 路径：caller 已知具体 event_ids，反查 + format
        event_brief = ""
        try:
            from openinvest.core.evidence_eligibility import EvidenceIntegrityError
            if _advisory:raise EvidenceIntegrityError("DATA_UNTRUSTED: advisory event_ids cannot read owner events")
            store = _get_event_store()
            if store is None:raise EvidenceIntegrityError("DATA_UNTRUSTED: requested event store unavailable")
            from openinvest.core.runner.event_brief import _pending_trigger_events, _read_trigger_event, _with_source_quality

            fetched: List[Dict[str, Any]] = []
            explicit_ids = set()
            for eid in dict.fromkeys(event_ids):
                event = _read_trigger_event(store, eid)
                if event is None:
                    raise EvidenceIntegrityError("DATA_UNTRUSTED: requested event no longer qualified or unavailable")
                fetched.append(event)
                explicit_ids.add(eid)
            event_brief = _with_source_quality(build_event_brief(fetched, as_of=event_as_of), store=store)
            for sym in symbols:
                try:
                    pending = _pending_trigger_events(sym, store, already_read=explicit_ids, strict=True)
                    if pending:
                        scoped_event_briefs[sym] = _with_source_quality(
                            build_event_brief(fetched + pending, as_of=event_as_of), store=store,
                        )
                except EvidenceIntegrityError as exc:
                    scoped_event_errors[sym] = exc
            if len(symbols) == 1:
                event_brief = scoped_event_briefs.get(symbols[0], event_brief)
        except Exception as e:  # noqa: BLE001
            from openinvest.core.evidence_eligibility import EvidenceIntegrityError
            if isinstance(e, EvidenceIntegrityError):
                raise
            raise EvidenceIntegrityError("DATA_UNTRUSTED: requested event source read failed") from e
        event_brief_source = "event_ids"
    elif effective_intel_mode == "none":
        event_brief = ""
        event_brief_source = "suppressed_by_intel:none"
    elif effective_intel_mode != "legacy":
        candidate_brief = (
            resolve_event_brief_multi(symbols)
            if event_as_of is None
            else resolve_event_brief_multi(symbols, as_of=event_as_of)
        )
        if has_bound_event_signals(candidate_brief):
            event_brief = candidate_brief
            event_brief_source = "multi_recall"
        else:
            event_brief = ""
            event_brief_source = f"suppressed_by_intel:{effective_intel_mode}"
    else:
        # 默认：跨资产 multi 召回 + 去重
        # event_as_of=None 时调用形态逐字不变（生产三路径零改动）
        event_brief = (resolve_event_brief_multi(symbols) if event_as_of is None
                       else resolve_event_brief_multi(symbols, as_of=event_as_of))
        event_brief_source = "multi_recall" if event_brief else "disabled"
    if event_brief:
        emit("event_brief_loaded", source=event_brief_source,
             preview=event_brief[:240])

    # ---- Step 4: shared macro_view ----
    # 市场级输入健康位（随每个资产的 transcript 落盘；资产级部分在 run_committee_for_symbol 算）
    shared_intel_bundle = load_intel_bundle(
        symbols[0],
        mode=effective_intel_mode,
        as_of=event_as_of,
        pm=pm,
    )
    shared_macro_intel = shared_intel_bundle["roles"].get("macro", "")
    shared_health: Dict[str, Any] = {
        "event_brief_source": event_brief_source,
        "intel_mode": shared_intel_bundle["mode"],
    }
    if macro_view_override is not None:
        macro_view = macro_view_override
        emit("macro_done", macro_preview=macro_view[:240], shared=True,
             from_override=True)
    else:
        emit("macro_start", symbols=symbols,
             event_brief_attached=bool(event_brief))
        try:
            macro_data = get_macro_data()
        except Exception as e:  # noqa: BLE001
            log.warning(f"get_macro_data 失败 graceful 退化空 dict: {e}")
            macro_data = {}
        role_input = _macro_role_input(macro_data, shared_health,
                                       live=event_as_of is None and research_as_of is None)
        if before_model is not None:
            before_model()
        macro_view = run_macro_view(
            role_input,
            event_brief=event_brief,
            analysis_as_of=datetime.now(timezone.utc).isoformat(),
            **({"intel_brief": shared_macro_intel} if shared_macro_intel else {}),
        )
        emit("macro_done", macro_preview=macro_view[:240], shared=True)

    # ---- Step 4.4: shared sentiment_brief（市场级情绪表盘，跨资产相同，跑一次）----
    # VIX 分位 + CNN F&G 是市场级指标，N 资产共享一份，避免每个资产各拉一次 VIX/CNN。
    # event_brief 已在上面 resolve，传进去给净情绪聚合行（纯计数，无新 IO）。
    if sentiment_brief_override is not None:
        sentiment_brief = sentiment_brief_override
    else:
        sentiment_brief = load_sentiment_brief(event_brief)
    if sentiment_brief:
        emit("sentiment_brief_loaded", preview=sentiment_brief[:240])

    # ---- Step 4.5: 构建概率表（共享，只读一次）----
    # 数据源 = 几十年 OHLC 直算（纯算术，0 LLM token），不再用 verdict_review 276 条。
    # 原因：regime→forward return 全是算术，样本量 (asset,regime) 16~80 → 900~4150。
    # verdict_review 源保留给命中率/confidence 校准（那些需要 LLM 真实输出）。
    prob_table: Dict[tuple, RegimeProbability] = {}
    try:
        prob_table = build_probability_table_from_ohlc(symbols)
        if prob_table:
            emit("probability_table_loaded", groups=len(prob_table))
    except Exception as e:  # noqa: BLE001
        log.warning(f"概率表构建失败 graceful 退化空 dict: {e}")

    # ---- Step 5: dispatch（串行 or 并行）----
    # 单资产 / max_workers<=1 → 走串行（避免 ThreadPoolExecutor 嵌套，外层 caller
    # 如 web_api 的 background task 已经在 worker thread 里跑时，再嵌内层 pool
    # 在 anyio TestClient 下会出现 future 不 resolve 的诡异问题）
    asset_committees: Dict[str, Dict[str, Any]] = {}
    errors: Dict[str, str] = {}
    model_options = {"before_model": before_model} if before_model is not None else {}

    def _run_one(sym: str) -> Dict[str, Any]:
        if sym in scoped_event_errors:
            raise scoped_event_errors[sym]
        asset_events = scoped_event_briefs.get(sym, event_brief)
        asset_macro = macro_view
        if macro_view_override is None and asset_events != event_brief:
            if before_model is not None:
                before_model()
            asset_macro = run_macro_view(
                role_input,
                event_brief=asset_events,
                analysis_as_of=datetime.now(timezone.utc).isoformat(),
                **({"intel_brief": shared_macro_intel} if shared_macro_intel else {}),
            )
        return run_committee_for_symbol(
            sym,
            max_debate_rounds=max_debate_rounds,
            progress_callback=progress_callback,
            shared_macro_view=asset_macro,
            event_brief=asset_events,
            portfolio_summary_override=portfolio_summary_override,
            sentiment_brief=sentiment_brief,  # 市场级共享，避免每资产各拉 VIX/CNN
            probability_table=prob_table,
            shared_input_health=shared_health,
            **model_options,
            _resolved_research=research,
            **({"_event_as_of": event_as_of} if event_as_of else {}),
            **({"intel_mode_override": intel_mode_override} if intel_mode_override is not None else {}),
            # prior_insights_override 不传 → service 内 load_prior_insights(sym)
            # 每个资产 insights 不同，session 不预加载
            # valuation_brief_override 不传 → service 内 load_valuation_brief(sym)
            # 估值 per-asset（不同资产 PE 不同），session 不预加载
        )

    def _record_result(sym: str, result: Any, err: Optional[str] = None) -> None:
        if err is not None:
            errors[sym] = err
            asset_committees[sym] = {"error": err}
            return
        if isinstance(result, dict) and "error" in result:
            errors[sym] = result["error"]
        asset_committees[sym] = result

    effective_workers = min(len(symbols), max_workers)
    if effective_workers <= 1 or len(symbols) <= 1:
        # 串行：跟 cron daily_report 原行为一致；TestClient / 嵌套 thread 安全
        for sym in symbols:
            try:
                _record_result(sym, _run_one(sym))
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"
                log.warning(f"session: {sym} 失败 ({on_asset_error}): {msg}")
                _record_result(sym, None, err=msg)
                if on_asset_error == "raise":
                    raise
    else:
        # 真并行：多资产用 ThreadPoolExecutor 提速
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            futures = {pool.submit(copy_context().run, _run_one, sym): sym for sym in symbols}
            for fut in futures:
                sym = futures[fut]
                try:
                    _record_result(sym, fut.result())
                except Exception as e:  # noqa: BLE001
                    msg = f"{type(e).__name__}: {e}"
                    log.warning(f"session: {sym} 失败 ({on_asset_error}): {msg}")
                    _record_result(sym, None, err=msg)
                    if on_asset_error == "raise":
                        raise

    # 全部失败 → 抛（caller 没法拼报告）
    if errors and len(errors) == len(symbols):
        raise RuntimeError(
            f"session: 全部 {len(symbols)} 个资产都失败: "
            + ", ".join(f"{s}={e[:200]}" for s, e in errors.items())  # 60 会把 no_data_error 的格式提示截掉
        )

    ended_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    emit("session_done", ok=len(symbols) - len(errors), errors=len(errors))

    session_kb_ids = list(
        dict.fromkeys([
            *shared_intel_bundle["kb_doc_ids"],
            *(
                did
                for res in asset_committees.values()
                if isinstance(res, dict)
                for did in ((res.get("input_health") or {}).get("kb_doc_ids") or [])
            ),
        ])
    )
    session_radar_ids = list(
        dict.fromkeys([
            *shared_intel_bundle["radar_topic_ids"],
            *(
                tid
                for res in asset_committees.values()
                if isinstance(res, dict)
                for tid in ((res.get("input_health") or {}).get("radar_topic_ids") or [])
            ),
        ])
    )

    return {
        "symbols": symbols,
        "macro_view": macro_view,
        "event_brief": event_brief,
        "sentiment_brief": sentiment_brief,
        "asset_committees": asset_committees,
        "errors": errors,
        "audit": {
            "shared_macro": True,
            "event_brief_source": event_brief_source,
            "event_brief_attached": bool(event_brief),
            "sentiment_brief_attached": bool(sentiment_brief),
            "intel_mode": shared_intel_bundle["mode"],
            "kb_doc_ids": session_kb_ids,
            "radar_topic_ids": session_radar_ids,
            "max_debate_rounds": max_debate_rounds,
            "max_workers": effective_workers,
            "started_at": started_at,
            "ended_at": ended_at,
        },
    }

__all__ = [
    "build_input_health_facts",
    "run_committee_for_symbol",
    "run_committee_session",
]
