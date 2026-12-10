"""analysis_cmds —— 只读分析类 skill 子命令

逐字搬运自 scripts/skill.py：
- cmd_status / cmd_strategy / cmd_history / cmd_what_if：薄封装 services/skill_views.py
  的计算体（与对应 /api/skill/* 端点共享，防 local/remote 漂移）。
- cmd_correlate：跨资产关联分析（无金额建议），pandas/yfinance/openai 延迟 import 保留在函数体。
- cmd_live_prices：一次拉齐 ^VIX / ^TNX / USDCNY / AUDCNY / NDQ / GC=F。
- cmd_event_check：事件层端到端 CLI 入口（db/services/jobs 延迟 import）。

本模块定义自有 ROOT 仅为承接 tests/test_onboarding_smoke.py 对 cmd_status 的
ROOT patch（cmd_status 实际不读 ROOT，此 patch 历史上是 no-op，定义 ROOT 是为了
patch 时不抛 AttributeError）。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from openinvest.skill_cmds._helpers import _print_json, _read_json_object, _safe_close
from openinvest.paths import INVEST_ROOT

# 本模块需自有 ROOT 以承接 test_onboarding 对 cmd_status 的 ROOT patch（no-op 但需符号存在）
ROOT = INVEST_ROOT

__all__ = [
    "cmd_brief",
    "cmd_status",
    "cmd_performance",
    "cmd_strategy",
    "cmd_history",
    "cmd_what_if",
    "cmd_correlate",
    "cmd_live_prices",
    "cmd_discipline",
    "cmd_event_check",
    "cmd_ingest_event",
    "cmd_pending_news",
    "cmd_collect_news",
    "cmd_event_history",
    "cmd_source_snapshot",
    "cmd_committee_review",
    "cmd_pending_committees",
    "cmd_news_sources",
    "cmd_decisions",
    "cmd_user_action_plan",
    "cmd_user_alpha_scoreboard",
    "cmd_explain_decision",
    "cmd_record_execution",
    "cmd_record_feedback",
]


# ---------- status ----------

def cmd_status(_: argparse.Namespace) -> None:
    """v2 通用化：从 cash dict + holdings list 读，对外保持原 JSON 结构兼容老 agent

    计算体在 services/skill_views.py（与 /api/skill/status 共享，防 local/remote 漂移）
    """
    from openinvest.services.skill_views import build_status_view
    _print_json(build_status_view())


# ---------- performance ----------

def cmd_performance(_: argparse.Namespace) -> None:
    """真实账户业绩（status["performance"] 同一块，单独拿更省 token）：
    TWR 30d/YTD/成立以来、XIRR、最大回撤、年化波动、vs 基准、数据质量。"""
    from openinvest.services.account_performance import build_account_performance
    _print_json(build_account_performance())


# ---------- strategy ----------

def cmd_strategy(_: argparse.Namespace) -> None:
    from openinvest.services.skill_views import build_strategy_view
    _print_json(build_strategy_view())


# ---------- history ----------

def cmd_history(args: argparse.Namespace) -> None:
    from openinvest.services.skill_views import build_history_view
    _print_json(build_history_view(args.n))


# ---------- what_if ----------

def cmd_what_if(args: argparse.Namespace) -> None:
    """通用化情景模拟：支持任意 yfinance symbol 涨跌 X% 后总市值变化

    新接口 (P1-F 修复)：
        run.sh what_if --symbol 510300.SS --pct -5      # 任意持仓涨跌
        run.sh what_if --symbol BTC-USD --price 65000   # 任意持仓变绝对价
    旧接口（兼容）：
        run.sh what_if --gold-pct -5
        run.sh what_if --ndq-pct -3
        run.sh what_if --audcny 5.0

    计算体在 services/skill_views.py（与 /api/skill/what_if 共享）
    """
    from openinvest.services.skill_views import build_what_if_view
    _print_json(build_what_if_view(
        symbol=args.symbol, pct=args.pct, price=args.price,
        gold_price=args.gold_price, gold_pct=args.gold_pct,
        ndq_price=args.ndq_price, ndq_pct=args.ndq_pct,
        audcny=args.audcny,
    ))


# ---------- correlate（通用市场分析，无金额建议） ----------

def cmd_correlate(args: argparse.Namespace) -> None:
    """跨资产关联分析 — 用户问"X 和 Y 有啥关联"、"X 趋势像 Y 吗"、"板块对比"

    跟 run_committee 不同:
    - 不需要 symbol 在 strategy.target_assets 里（任何 yfinance symbol 都行）
    - 不需要用户已持有
    - **不输出 BUY/SELL/alloc**（纯分析，无金额建议）
    - 输出: 相关系数矩阵 + sector/industry + 跟 macro 的关联

    示例:
        skill correlate --symbols NDQ.AX,0700.HK,510300.SS
        skill correlate --symbols AAPL,GOOGL,MSFT --period 1y --with-llm
    """
    import pandas as pd
    import yfinance as yf

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if len(symbols) < 2:
        _print_json({"status": "error", "error": "至少 2 个 symbol 才能算相关性"})
        sys.exit(1)
    period = args.period or "6mo"

    # 1. 拉每个 symbol 历史价（直接走 yfinance 拿真 period 长度数据）
    closes: Dict[str, pd.Series] = {}
    for sym in symbols:
        df = yf.Ticker(sym).history(period=period)
        if df is None or df.empty:
            _print_json({"status": "error", "error": f"{sym} 拿不到历史数据"})
            sys.exit(1)
        closes[sym] = df["Close"]

    # 2. 算 pairwise pearson correlation（基于日收益率，不是绝对价）
    # 跨市场（港股 / A 股 / 美股）交易日对齐后会很多 NaN，所以归一化到日期（去掉时区）
    # + 用 pd.DataFrame.corr() 自动按 pairwise 可用日期算（不要求所有 symbol 同时有值）
    closes_normalized = {}
    for sym, s in closes.items():
        s2 = s.copy()
        # 去掉时区（不同市场 tzinfo 不同）+ 归一化到日期
        s2.index = pd.to_datetime(s2.index).tz_localize(None).normalize()
        closes_normalized[sym] = s2.pct_change()

    returns_df = pd.DataFrame(closes_normalized)
    # corr() 自动按 pairwise non-NaN 算，min_periods 防小样本噪音
    n_per_sym = {sym: int(returns_df[sym].notna().sum()) for sym in symbols}
    min_pairwise = min(n_per_sym.values())
    if min_pairwise < 20:
        _print_json({
            "status": "error",
            "error": f"最少 symbol 只有 {min_pairwise} 天数据，样本太少",
            "per_symbol_days": n_per_sym,
        })
        sys.exit(1)
    corr_matrix = returns_df.corr(min_periods=20).round(3)

    # 3. 拉 sector / industry（yfinance .info）
    import yfinance as yf
    sectors: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        try:
            info = yf.Ticker(sym).info
            sectors[sym] = {
                "sector": info.get("sector") or info.get("quoteType") or "—",
                "industry": info.get("industry") or "—",
                "name": info.get("longName") or info.get("shortName") or sym,
            }
        except Exception:
            sectors[sym] = {"sector": "—", "industry": "—", "name": sym}

    # 4. 跟 macro 因子的 correlation（VIX, TNX, USDCNY）
    macro_corr: Dict[str, Dict[str, float]] = {}
    for macro_sym, label in [("^VIX", "vix"), ("^TNX", "tnx"), ("USDCNY=X", "usdcny")]:
        try:
            macro_df = yf.Ticker(macro_sym).history(period=period)
            if macro_df is None or macro_df.empty:
                continue
            macro_returns = macro_df["Close"].copy()
            macro_returns.index = pd.to_datetime(macro_returns.index).tz_localize(None).normalize()
            macro_returns = macro_returns.pct_change()
            for sym in symbols:
                sym_returns = returns_df[sym].dropna()
                aligned = pd.concat([sym_returns, macro_returns], axis=1, join="inner").dropna()
                if len(aligned) < 20:
                    continue
                c = float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1]))
                macro_corr.setdefault(sym, {})[label] = round(c, 3)
        except Exception:
            continue

    # 5. 找最强 pairwise 相关 + 共同 macro 因子
    pairs: List[Tuple[str, str, float]] = []
    for i, a in enumerate(symbols):
        for b in symbols[i + 1:]:
            pairs.append((a, b, float(corr_matrix.loc[a, b])))
    pairs.sort(key=lambda x: -abs(x[2]))

    out: Dict[str, Any] = {
        "status": "ok",
        "symbols": symbols,
        "period": period,
        "n_trading_days": len(returns_df),
        "correlation_matrix": {a: {b: float(corr_matrix.loc[a, b]) for b in symbols} for a in symbols},
        "strongest_pair": {
            "a": pairs[0][0], "b": pairs[0][1], "correlation": pairs[0][2],
        } if pairs else None,
        "sector_industry": sectors,
        "macro_correlation": macro_corr,
        "interpretation_hint": (
            "correlation > 0.7: 强正相关（同涨同跌）；0.3~0.7 中等；< 0.3 弱相关。"
            "macro_correlation 正 = 跟该 macro 因子同向。**无金额建议**——用户没持有，"
            "纯分析市场关系。"
        ),
    }

    # 6. 可选 LLM 给一句话总结
    if args.with_llm:
        from openinvest.utils.llm import get_llm_config_safe, needs_thinking_disabled, sampling_kwargs
        api_key, base_url, model_name, _provider = get_llm_config_safe()
        if not api_key:
            out["llm_summary"] = "(--with-llm 需要 LLM_API_KEY 或 DEEPSEEK_API_KEY)"
        else:
            try:
                from openai import OpenAI
                from openinvest.utils.llm import openai_client_kwargs
                client = OpenAI(**openai_client_kwargs(api_key, base_url))
                ctx = json.dumps({
                    "symbols": symbols, "corr": out["correlation_matrix"],
                    "sectors": sectors, "macro_corr": macro_corr,
                }, ensure_ascii=False)
                resp = client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": (
                            "你是金融关联分析师。给定多个资产的相关性矩阵 + sector + macro 关联，"
                            "用 ≤100 字中文说明它们的关系。"
                            "**禁止给买卖建议** —— 用户只问关联，没问该不该交易。"
                            "重点：共同驱动因子是什么？什么时候联动？"
                        )},
                        {"role": "user", "content": ctx},
                    ],
                    **sampling_kwargs(model_name, 0.2),
                    timeout=30,
                    # DeepSeek v4 需要 disable thinking；千问/智谱/OpenAI 不需要
                    extra_body={"thinking": {"type": "disabled"}} if needs_thinking_disabled(model_name) else None,
                )
                out["llm_summary"] = resp.choices[0].message.content
            except Exception as e:
                out["llm_summary"] = f"(LLM 失败: {e})"

    _print_json(out)


# ---------- brief ----------

def cmd_brief(args: argparse.Namespace) -> None:
    """给宿主 Agent 的离线账本摘要（插件钩子注入用）：持仓 / 关注 / 今日裁决 / 待办 / 调度器。不联网。

    --text 输出一段纯文本（钩子直接拿 stdout 当上下文），默认 JSON。--text 读失败时退化成只有路由规则的
    一句、仍 exit 0——钩子拿 stdout 当上下文，不能注入一段 traceback。
    """
    from openinvest.services import agent_brief

    if not args.text:
        _print_json(agent_brief.build_brief(ROOT))
        return
    try:
        text = agent_brief.render_brief_text(agent_brief.build_brief(ROOT))
    except Exception as e:  # noqa: BLE001
        print(f"[brief] 读账本失败，只输出路由规则: {type(e).__name__}: {e}", file=sys.stderr)
        text = agent_brief.render_fallback_text()
    real_stdout = getattr(sys, "__stdout__", sys.stdout)
    real_stdout.write(text + "\n")
    real_stdout.flush()


# ---------- live_prices ----------

def cmd_live_prices(_: argparse.Namespace) -> None:
    from openinvest.utils.gold_price import get_gold_snapshot
    snap = get_gold_snapshot(offset_pct=0.0)
    out = {
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "GC_F_usd_per_oz": snap.gold_usd_per_oz if snap else None,
        "gold_cny_per_gram_spot": round(snap.spot_cny_per_gram, 2) if snap else None,
        "USDCNY": snap.usdcny_rate if snap else None,
        "AUDCNY": _safe_close("AUDCNY=X"),
        "NDQ_AX": _safe_close("NDQ.AX"),
        "VIX": _safe_close("^VIX"),
        "TNX": _safe_close("^TNX"),
    }
    _print_json(out)


def cmd_discipline(_: argparse.Namespace) -> None:
    """委员会纪律台账(只读,零 LLM):默认不作为率(HOLD 占比)+ 拦截冲动操作次数 + 反事实省/费钱。
    对齐 ADR-023——委员会可证价值是纪律/透明,不是 alpha。等价 GET /api/discipline。"""
    from openinvest.services.discipline import discipline_summary, render_discipline_md
    s = discipline_summary()
    _print_json({"summary": s, "markdown": render_discipline_md(s)})


def cmd_user_action_plan(args: argparse.Namespace) -> None:
    from openinvest.services.action_plan import build_action_plan

    path = getattr(args, "research_bundle_ref", None)
    _print_json(build_action_plan(research_bundle_ref=_read_json_object(path) if path else None))


def cmd_user_alpha_scoreboard(args: argparse.Namespace) -> None:
    from openinvest.services.user_alpha import user_alpha_scorecard
    _print_json(user_alpha_scorecard(days=args.days, window_days=args.window_days))


def cmd_decisions(args: argparse.Namespace) -> None:
    """统一决策视图(只读,零 LLM)：决议 ↔ 规则干预 ↔ 用户执行 ↔ 事后结果 读时 join。
    等价 GET /api/decisions。issue #133 Decision 9。"""
    from openinvest.core.decision_ledger import decisions_view
    _print_json(decisions_view(days=args.days, symbol=args.symbol,
                               verdict=args.verdict, limit=args.limit))


def cmd_explain_decision(args: argparse.Namespace) -> None:
    """单条决议完整回放：辩论全文 + CIO memo + path snapshot。等价 MCP explain_decision。"""
    from openinvest.core.decision_ledger import explain_decision
    out = explain_decision(args.decision_id)
    _print_json(out)
    if out.get("status") == "error":
        sys.exit(1)


def cmd_record_execution(args: argparse.Namespace) -> None:
    """记录用户对某决议的执行/拒绝 + 原因（宿主 Agent 采集后回写）。
    等价 POST /api/decisions/execution。"""
    from openinvest.core.decision_ledger import record_execution
    try:
        rec = record_execution(
            decision_id=args.decision_id,
            executed=not args.rejected,
            reason=args.reason,
            trade_ids=args.trade_ids, reported_fills=args.reported_fills, context_id=args.context_id, fill_status=args.fill_status,
            idempotency_key=args.idempotency_key, plan_ref=args.plan_ref,
        )
    except ValueError as e:
        # 与其它子命令同契约：错误也走 stdout 结构化 JSON，不吐 traceback
        _print_json({"status": "error", "error": str(e)})
        sys.exit(1)
    _print_json(rec)


def cmd_record_feedback(args: argparse.Namespace) -> None:
    from openinvest.core.decision_ledger import record_feedback
    try:
        rec = record_feedback(args.decision_id, args.feedback_status, reason=args.reason,
                              display_confirmed=args.display_confirmed, context_id=args.context_id,
                              idempotency_key=args.idempotency_key, plan_ref=args.plan_ref)
    except ValueError as e:
        _print_json({"status": "error", "error": str(e)})
        sys.exit(1)
    _print_json(rec)


def cmd_ingest_event(args) -> None:
    """agent 投喂新闻进事件账本（等价 MCP ingest_event，#153 方案①）"""
    from openinvest.services.event_ingest import ingest_events
    def _csv(v):
        return [x.strip() for x in (v or "").split(",") if x.strip()] or None
    result = ingest_events([{
        "title": args.title, "url": args.url,
        "snippet": args.snippet or "", "source": args.source or "",
        "published_at": args.ts,
        "one_line_claim": getattr(args, "claim", None), "stance": getattr(args, "stance", None),
        "severity": getattr(args, "severity", None), "event_type": getattr(args, "event_type", None),
        "affected_symbols": _csv(getattr(args, "symbols", None)),
        "entities": _csv(getattr(args, "entities", None)),
        "source_snapshot_id":getattr(args,"source_snapshot_id",None),
        "release_comparison": args.release_comparison,
    }], ingested_by=getattr(args, "ingested_by", "host-agent") or "host-agent")
    _print_json(result)
    if result.get("status") == "error":
        sys.exit(1)


def cmd_pending_news(args) -> None:
    """agent 模式待办：等 Agent 归一化的新闻（等价 MCP pending_news）"""
    from openinvest.services.agent_queue import pending_news
    _print_json(pending_news(limit=args.limit, dismiss_urls=args.dismiss or [],dismiss_source_ids=getattr(args,"dismiss_source_ids",None) or [],include_expired=getattr(args,"include_expired",False)))


def cmd_collect_news(args) -> None:
    from openinvest.services.news_collection import collect,inspect_candidates
    if args.inspect_pending:
        _print_json(inspect_candidates());return
    try:result=collect(since=args.since,max_pages=args.max_pages,max_seconds=args.max_seconds,overlap_hours=args.overlap_hours)
    except (ValueError,OSError) as exc:
        _print_json({"status":"error","error":type(exc).__name__,"reason":"source_collection_or_state_unavailable"});sys.exit(2)
    _print_json(result)
    if result["status"]!="ok":sys.exit(2)


def cmd_event_history(args) -> None:
    from openinvest.services.skill_views import build_event_history_view
    result=build_event_history_view(hours=args.hours,limit=args.limit)
    _print_json(result)
    if result["status"]!="ok":sys.exit(1)


def cmd_source_snapshot(args):
    from openinvest.utils.advisory import is_advisory_mode
    from openinvest.services.news_collection import source_snapshot
    if is_advisory_mode():
        _print_json({"status":"unavailable","reason":"private_source_snapshot"});sys.exit(1)
    try:_print_json({"status":"ok",**source_snapshot(args.snapshot_id)})
    except (ValueError,OSError) as exc:
        _print_json({"status":"unavailable","reason":str(exc)});sys.exit(1)


def cmd_committee_review(args) -> None:
    from openinvest.core.memory_store import MemoryStore
    from openinvest.utils.advisory import is_advisory_mode
    from openinvest.services.reasoning_review import submitted_review
    if is_advisory_mode():
        _print_json({"status":"unavailable","reason":"private_review_context"});sys.exit(1)
    try:_print_json(submitted_review(MemoryStore().root,args.context_id))
    except (ValueError,OSError,KeyError,TypeError):
        _print_json({"status":"unavailable","reason":"bound_review_retrieval_failed"});sys.exit(1)


def cmd_pending_committees(args) -> None:
    """agent 模式待办：触发的委员会重跑请求（等价 MCP pending_committees）"""
    from openinvest.services.agent_queue import pending_committees
    _print_json(pending_committees())


def cmd_news_sources(args) -> None:
    """新闻源清单管理（等价 MCP news_sources/add_news_source/remove_news_source）"""
    from openinvest.services.news_sources.rss_feed import (
        MAX_EXTRA_FEEDS, add_extra_feed, load_default_feeds, load_extra_feeds,
        remove_extra_feed)
    if getattr(args, "add", None):
        try:
            _print_json({"status": "ok", **add_extra_feed(args.add[0], args.add[1])})
        except ValueError as e:
            _print_json({"status": "error", "error": str(e)})
            sys.exit(1)
        return
    if getattr(args, "remove", None):
        if remove_extra_feed(args.remove):
            _print_json({"status": "ok", "removed": args.remove})
        else:
            _print_json({"status": "error", "error": f"额外源里没有 {args.remove!r}"})
            sys.exit(1)
        return
    _print_json({"default": load_default_feeds(), "extra": load_extra_feeds(),
                 "max_extra": MAX_EXTRA_FEEDS})


def cmd_event_check(args: argparse.Namespace) -> None:
    """CLI 入口：事件层端到端。

    - 默认 dry-run：拉源 + 归一化 + 入库，不发邮件不触委员会
    - --live：发邮件 + 触委员会
    - --recall SYM：测 RAG 召回（不动新闻）
    """
    import json as _json

    if args.recall:
        from openinvest.db.event_store import EventStore
        from openinvest.services.embeddings import DEFAULT_DIM, embed_query
        store = EventStore(embedding_dim=DEFAULT_DIM)
        q_embed = embed_query(args.recall) if store.vec_loaded else None
        events = store.recall(args.recall, query_embedding=q_embed)
        print(_json.dumps(events, ensure_ascii=False, indent=2, default=str))
        return

    from openinvest.jobs.event_watch import run as event_watch_run
    out = event_watch_run(dry_run=not args.live)
    print(_json.dumps(out, ensure_ascii=False, indent=2, default=str))
