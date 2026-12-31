"""analysis_cmds —— 只读分析类 skill 子命令

逐字搬运自 scripts/skill.py：
- cmd_status / cmd_strategy / cmd_history / cmd_what_if：薄封装 services/skill_views.py
  的计算体（与对应 /api/skill/* 端点共享，防 local/remote 漂移）。
- cmd_correlate：复用 services/asset_correlation.py 的跨资产日收益率分析。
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
    """跨资产日收益率相关性，附板块及宏观因子关联。"""
    import yfinance as yf

    from openinvest.services.asset_correlation import build_correlation

    symbols = list(dict.fromkeys(s.strip().upper() for s in args.symbols.split(",") if s.strip()))
    if len(symbols) < 2:
        _print_json({"status": "error", "error": "至少 2 个 symbol 才能算相关性"})
        sys.exit(1)

    period = args.period or "6mo"
    out = build_correlation(symbols, lambda symbol: yf.Ticker(symbol).history(period=period),
                            with_market_context=True)
    out["period"] = period
    if out["status"] != "ok":
        out["error"] = "缺少足够的共同交易日收益率，无法计算相关性"
        _print_json(out)
        sys.exit(1)

    out["interpretation_hint"] = "相关系数绝对值 ≥ 0.7 为强相关，正负表示同向或反向。"
    if args.with_llm:
        from openai import OpenAI, OpenAIError

        from openinvest.utils.llm import get_llm_config_safe, needs_thinking_disabled, sampling_kwargs
        api_key, base_url, model_name, _provider = get_llm_config_safe()
        if not api_key:
            out["llm_summary"] = "(--with-llm 需要 LLM_API_KEY 或 DEEPSEEK_API_KEY)"
        else:
            context = json.dumps({
                "symbols": symbols, "corr": out["correlation_matrix"],
                "sectors": out["sector_industry"], "macro_corr": out["macro_correlation"],
            }, ensure_ascii=False)
            try:
                from openinvest.utils.llm import openai_client_kwargs
                client = OpenAI(**openai_client_kwargs(api_key, base_url))
                response = client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": (
                            "你是金融关联分析师。给定多个资产的相关性矩阵 + sector + macro 关联，"
                            "用 ≤100 字中文说明它们的关系。"
                            "**禁止给买卖建议** —— 用户只问关联，没问该不该交易。"
                            "重点：共同驱动因子是什么？什么时候联动？"
                        )},
                        {"role": "user", "content": context},
                    ],
                    **sampling_kwargs(model_name, 0.2),
                    timeout=30,
                    extra_body={"thinking": {"type": "disabled"}} if needs_thinking_disabled(model_name) else None,
                )
                out["llm_summary"] = response.choices[0].message.content
            except OpenAIError as exc:
                out["llm_summary"] = f"(LLM 失败: {type(exc).__name__})"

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
    from openinvest.services.agent_queue import dispose_expired_news, pending_news
    if getattr(args, "dismiss_expired", False):
        _print_json(dispose_expired_news(
            older_than_hours=getattr(args, "older_than_hours", 48.0),
            operator=getattr(args, "operator", "operator"),
            reason=getattr(args, "reason", "expired_backlog_cleanup"),
            dry_run=getattr(args, "dry_run", False),
        ))
        return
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
