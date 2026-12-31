"""MCP adapter（issue #133 Phase 3）—— 薄包装层，零业务逻辑。

两种 transport：
- **stdio（默认）**：Claude Code（或任意 MCP client）按 session spawn 本进程，
  stdin/stdout 说 JSON-RPC，无端口。没有别的调度器在跑时顺带拉起一个调度器子进程
  （`_start_embedded_scheduler`），随本进程退出。
- **streamable-HTTP（`--http`，BETA）**：remote MCP——hub 上常驻，spoke 机器的 agent
  直连 `http://hub:8766/mcp`，替代旧的"CLI → REST 转发"（INVEST_API_BASE）路径。
  鉴权复用 INVEST_API_TOKEN（与 web_api 同一 bearer 语义），/health 豁免探活。

写安全与 CLI / web API 并存同一模型（with_portfolio_tx fcntl 锁）。

工具刻意克制在高频能力（80+ REST 端点全暴露会撑爆 agent context），
全部复用 service 层 / PortfolioManager / decision_ledger——与 CLI、REST 同源，
防三 adapter 漂移。委员会 Coordinator 的出题/收卷（prepare_committee /
submit_committee）2026-10-18 起也在此暴露：方向改为"插件不持模型 key、推理由宿主
Agent 负责"，纯 MCP 的 agent 也要能走（推翻 Decision 5：那时只把 Coordinator 当
Claude Code Skill 的专属流程）。

注册（本地开发）：
    claude mcp add openinvest -- uv --directory <repo> run python -m connectors.mcp_server
注册（remote spoke → hub）：
    claude mcp add --transport http openinvest https://<hub>/mcp \\
        --header "Authorization: Bearer $INVEST_API_TOKEN"
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime
from functools import partial, wraps
from inspect import iscoroutinefunction
from typing import Annotated, Any, Dict, List, Literal, Optional

import anyio
from pandas.errors import DatabaseError
from pydantic import Field, StrictBool, StrictInt, StrictStr
from yaml import YAMLError

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import Icon, Tool, ToolAnnotations
from openinvest.calc.news_reaction import ReleaseComparison
from openinvest.core.decision_calc import FeedbackReason, FeedbackStatus, FillStatus
from openinvest.core.schemas import ActionPlanPolicy, ReportedFill
from openinvest.services.asset_correlation import (
    DEFAULT_CORRELATION_DAYS, MAX_CORRELATION_DAYS, MAX_CORRELATION_SYMBOLS, MIN_CORRELATION_DAYS,
)
from openinvest.services.holdings_import import MAX_IMPORT_BYTES, MAX_IMPORT_ROWS
from openinvest.utils.advisory import is_advisory_mode, require_research_account
from openinvest.utils.read_only import read_only_storage
from openinvest.utils.symbols import safe_symbol

# client（Claude Code 等）靠这些 hint 决定要不要弹确认：
# 读工具零确认放行；动钱工具必须过 destructiveHint 闸——status 和 sell 不能同级
_RO = ToolAnnotations(readOnlyHint=True)
_MONEY = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)
# 动钱工具的可选幂等键（ADR-016）：client 自己生成（uuid4）；超时 / 结果未知时重试**复用同一个
# key**，账本只记一次，之后同 key 返回 {"status": "duplicate"}。不传 = 旧行为（每次都入账）。
_IDEM_FIELD = Field(description=(
    "Optional client-generated key (e.g. a UUID4). When retrying this SAME call after a "
    "timeout or an unknown result, reuse the same key: the ledger records it once and later "
    "calls return {\"status\": \"duplicate\"} without touching cash or holdings. Only the key "
    "is compared, not the arguments — a different order (other symbol/units/price/amount) "
    "needs a new key, or it is silently treated as the retry."))
_ResearchRef = Annotated[dict[str, str] | None, Field(
    description="Optional cached reference from research_bundle get with universe_id, version and sha256."
)]
_CLOSED_ARGUMENT_TOOLS = frozenset({"performance", "correlate", "portfolio_brief", "delete_holding", "import_holdings"})


class OpenInvestMCP(FastMCP):
    """Reject undeclared arguments for ledger tools whose schemas must be closed."""

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            if tool.icons is None:
                tool.icons = self.icons
            if tool.name in _CLOSED_ARGUMENT_TOOLS:
                tool.inputSchema = {**tool.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        if name in _CLOSED_ARGUMENT_TOOLS:
            tool = self._tool_manager.get_tool(name)
            if tool is not None and arguments.keys() - tool.parameters.get("properties", {}).keys():
                raise ToolError("Unexpected tool arguments. Use only the fields in the tool schema.")
        return await super().call_tool(name, arguments)


_WEBSITE = "https://openinvest.involutionhell.com"

mcp = OpenInvestMCP(
    "openinvest",
    website_url=_WEBSITE,
    icons=[
        Icon(src=f"{_WEBSITE}/mcp-icon.png", mimeType="image/png", sizes=["512x512"], theme="light"),
        Icon(src=f"{_WEBSITE}/mcp-icon-dark.png", mimeType="image/png", sizes=["512x512"], theme="dark"),
    ],
    instructions=(
        "openInvest — an investment decision runtime built for AI agents. "
        "Read/write portfolio, live prices, and the decision ledger; run a 4-role LLM "
        "investment committee (Direct path). Default currency for amounts is CNY. "
        "This is the user's own ledger: for any question about stocks, funds, ETFs, gold, crypto, "
        "markets, macro, buying or selling, or the user's money, call status / live_prices here first "
        "(the symbol may already be a holding) and only then add web search. "
        "Use record_feedback for the user's stated decision and record_execution for reported fills. "
        "Never place real orders: this runtime is decision support only; the human executes."
    ),
)


def _tool(**options):
    """Keep blocking service/market IO off the MCP event loop.

    FastMCP's synchronous tool dispatch runs inline. Register an async adapter
    while leaving the original callable and its schema available to Python
    callers. Ledger writes still use the service layer's transaction locks.
    """
    def register(fn):
        if iscoroutinefunction(fn):
            mcp.tool(**options)(fn)
        else:
            @wraps(fn)
            async def threaded(**kwargs):
                return await anyio.to_thread.run_sync(partial(fn, **kwargs))

            mcp.tool(**options)(threaded)
        return fn

    return register


def _pm():
    from openinvest.core.portfolio_manager import PortfolioManager
    return PortfolioManager()


# 顾问模式白名单：委员会分析仍可用的工具，其余一律经 _check_advisory() 拒绝。
# 单一可信源——test_mcp_server.py::test_advisory_mode_gate_is_closed_set 用它反向
# 校验源码：不在这个集合里的工具必须显式调 _check_advisory()，新增工具漏加闸会
# 直接测试红（而不是悄悄放行给群聊陌生人）。
#
# what_if / record_execution 原本在顾问模式放行，收紧为拒绝：
# - what_if 是"对当前真实持仓做假设推演"，本质就是读持仓，泄露仓位和浮盈；
# - record_execution 写真实决策账本，顾问模式下群友既拿不到真实 decision_id
#   （decisions/history 已拒绝），放行也没有合法用途，只有被用来污染账本的风险。
# ingest_event 不放行：入库的事件会被之后的顾问分析召回进 prompt。
ADVISORY_ALLOWED_TOOLS = frozenset({
    "run_committee", "explain_decision", "live_prices",
    # 新闻源管理放行：只读写本实例自己 INVEST_HOME 的 rss_feeds.yml，不碰持仓/
    # 账本；顾问部署本就要求独立 INVEST_HOME（见 docs/wiki/08），群聊加的源只
    # 影响顾问实例自己的抓取。滥用护栏在 service 层（probe 校验 + MAX_EXTRA_FEEDS）。
    "news_sources", "add_news_source", "remove_news_source",
})

# Scheduled analysis can write evidence and verdicts, never money, positions,
# user constraints, source configuration or execution feedback.
AUTOMATION_ALLOWED_TOOLS=frozenset({
    "doctor","status","strategy","live_prices",
    "collect_news","event_history","pending_news","source_snapshot","ingest_event","pending_committees",
    "prepare_committee","submit_committee","committee_review","quality_status","daily_report",
})


def _check_advisory():
    """Disable portfolio-sensitive tools in INVEST_ADVISORY_MODE (guest/advisory mode)."""
    if is_advisory_mode():
        raise RuntimeError(
            "INVEST_ADVISORY_MODE=1: this tool is disabled in advisory mode. "
            f"Only these tools are available: {', '.join(sorted(ADVISORY_ALLOWED_TOOLS))}."
        )


def _ledger_errors(fn):
    """Preserve the error cause without sending filesystem or provider details to MCP clients."""
    @wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (sqlite3.Error, DatabaseError) as exc:
            raise ToolError("Could not access the ledger or market database.") from exc
        except (OSError, YAMLError, ValueError) as exc:
            raise ToolError("Could not complete the ledger operation.") from exc
    return run


# ---------- 只读 ----------

@_tool(annotations=_RO)
def status() -> Dict[str, Any]:
    """Get a full snapshot of the user's portfolio: cash balances per currency,
    every holding with units / average cost / live price, and unrealized P&L
    per position and in total.

    Use when the user asks "show my portfolio", "how is my P&L", or before
    proposing any trade. Read-only; fetches live quotes, so values change
    between calls.

    Returns:
        Object with `cash` (currency → amount), `all_holdings` (every position,
        priced the same way whatever the symbol: units, avg_cost, live price,
        market value, pnl_pct; null price fields when a quote is unavailable;
        each carries `alerts`, the user's per-asset alert lines with the
        distance still to go, e.g. "距 price_below 还有 3.2%" — a tracked asset
        with alert lines but no holding row appears as an is_tracking_only row),
        `total_assets_cny`, `total_assets_valuation_status` (per holding / cash
        currency / pending_fund:<currency>: ok, cost_fallback, missing_price,
        missing_fx, excluded, tracking_only or zero_units), and optional
        `total_assets_excludes` / `total_assets_warning` for omitted assets or
        unavailable quotes valued at cost. Check these before treating the total
        as a complete market valuation; ok describes inclusion, not quote freshness
        (see each holding's is_stale / source_observation).
        `fx` (rate to CNY per non-CNY currency in use), an
        optional `gold` summary when a gold-per-gram holding exists, and
        `performance` (real-account TWR 30d / YTD / since inception, XIRR, max
        drawdown with peak/trough dates, annualised volatility, return vs the
        configured benchmark, `price_basis` per symbol (raw | adjusted), and data_quality;
        or {"status": "insufficient_history"} until the ledger spans 2 trading days),
        `income_30d` (dividends / interest received in the last 30 days by currency;
        only present when there are any), and `pending_fund_orders` +
        `pending_fund_orders_line` (off-exchange fund orders placed but not yet
        confirmed — cash already deducted, `total_assets_cny` counts them at face
        value; only present when there are any).
    """
    _check_advisory()
    from openinvest.services.skill_views import build_status_view
    return build_status_view()


@_tool(annotations=_RO)
@_ledger_errors
def performance() -> dict[str, Any]:
    """Read account returns, drawdown, volatility, XIRR, benchmark and valuation dates.

    This uses the same ledger replay as `openinvest performance` and reads the
    existing market cache. Inspect `status`,
    `data_quality` and `price_basis` before quoting results. An empty or short history
    returns `insufficient_history`. An uninitialized ledger returns `needs_setup`.
    """
    _check_advisory()
    from openinvest.db.market_store import market_price_snapshot
    from openinvest.services.account_performance import build_account_performance
    with read_only_storage(), market_price_snapshot() as prices:
        return build_account_performance(cached_prices=prices)


@_tool(annotations=_RO)
@_ledger_errors
def correlate(
    symbols: Annotated[Optional[list[StrictStr]], Field(
        max_length=MAX_CORRELATION_SYMBOLS, description="Tickers. Omit to use this ledger's holdings and watchlist.",
    )] = None,
    days: Annotated[StrictInt, Field(
        ge=MIN_CORRELATION_DAYS, le=MAX_CORRELATION_DAYS, description="Calendar days ending today.",
    )] = DEFAULT_CORRELATION_DAYS,
) -> dict[str, Any]:
    """Compare daily returns with a Pearson matrix and an alert for each |r| >= 0.7 pair.

    Includes per-symbol and pairwise sample counts and reasons for missing results.
    Reads the existing market cache. Each pair needs at least 20 shared
    return dates. Undefined coefficients are null.
    """
    _check_advisory()
    from openinvest.services.asset_correlation import build_portfolio_correlation
    with read_only_storage():
        return build_portfolio_correlation(symbols, days)


@_tool(annotations=_RO)
@_ledger_errors
def portfolio_brief() -> dict[str, Any]:
    """Get a compact, offline ledger summary for this account.

    Includes holdings, watchlist, cash and invested allocation drift from strategy
    targets, discipline counts, recent verdicts and pending work. Valuation uses
    cached closes and FX with recorded cost as a fallback for missing prices.
    If the current SQLite WAL is inaccessible, affected pending counts are null
    and `pending_stale` is true.
    """
    _check_advisory()
    from openinvest.paths import INVEST_ROOT
    from openinvest.services.agent_brief import build_brief
    with read_only_storage():
        return build_brief(INVEST_ROOT, account_view=True)


@_tool(annotations=_RO)
def doctor() -> Dict[str, Any]:
    """Health check, the first call of a session (same output as `run.sh doctor`,
    for agents without shell access): is onboarding done, and which optional
    pieces are missing.

    `status` is "ready" when memory (user / strategy / portfolio) is initialized,
    or "needs_setup" when it is not (or portfolio.md is still the v1 format) —
    only then hand over to the `invest-setup` skill. A missing LLM key or mail
    credentials never makes it "needs_setup": those `checks` entries are marked
    `optional_for_coordinator` / `optional_for_email`. The Coordinator path
    (`prepare_committee` + subagents) works without a key; only the Direct path
    (`run_committee`, cron) needs one, see `direct_ready`.

    Read-only; makes one short HTTP probe to the configured LLM endpoint when a
    key is set.

    Returns:
        Object with `status`, `version`, `coordinator_ready`, `direct_ready`,
        `next_step`, and `checks` (name / status / detail / hint per check).
    """
    _check_advisory()
    from openinvest.paths import INVEST_ROOT
    from openinvest.services.skill_views import build_doctor_view
    return build_doctor_view(INVEST_ROOT)


@_tool(annotations=_RO)
def strategy() -> Dict[str, Any]:
    """Get the user's investment strategy: target stock/cash allocation, the
    list of tracked assets (per-asset investment cap, purchase channel, fee
    settings), and long-term insights distilled by the nightly Dreaming
    memory-consolidation job.

    Use when deciding whether a proposed trade fits the user's plan, or when
    the user asks "what is my strategy / what am I tracking". Read-only.

    Returns:
        Object with `target_allocation` (stock/cash ratios), `target_assets`
        (tracked symbols with constraints), and `insights` (distilled
        lessons from past decisions).
    """
    _check_advisory()
    from openinvest.services.skill_views import build_strategy_view
    return build_strategy_view()


@_tool(annotations=_RO)
def history(
    n: Annotated[int, Field(description="Maximum number of recent trades to return.")] = 10,
) -> Dict[str, Any]:
    """Get the most recent trade records and committee verdict history.

    Use when the user asks "what did I buy recently" or "what did the
    committee decide lately". Read-only.

    Args:
        n: Maximum number of recent trades to return (default 10).

    Returns:
        Object with `trades` (each with symbol, direction, units, price,
        timestamp, status) and recent committee verdict records.
    """
    _check_advisory()
    from openinvest.services.skill_views import build_history_view
    return build_history_view(n)


@_tool(annotations=_RO)
def live_prices() -> Dict[str, Any]:
    """Fetch a one-shot market backdrop: spot gold (USD/oz and CNY/gram),
    USDCNY and AUDCNY FX rates, the NDQ.AX ETF price, the VIX volatility
    index, and the 10-year US Treasury yield (TNX). A fixed set of reference
    instruments, independent of what the user holds (use `status` for the
    user's own positions).

    Use for quick market context before analysis or when the user asks
    "how is the market / what's the gold price". Read-only; single batch,
    no arguments.

    Returns:
        Object keyed by instrument (GC_F_usd_per_oz, gold_cny_per_gram_spot,
        USDCNY, AUDCNY, NDQ_AX, VIX, TNX) plus `as_of` ISO timestamp. A field
        is null when its upstream quote is unavailable.
    """
    from datetime import datetime
    from openinvest.services.skill_views import _safe_close
    from openinvest.utils.gold_price import get_gold_snapshot
    snap = get_gold_snapshot(offset_pct=0.0)
    return {
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "GC_F_usd_per_oz": snap.gold_usd_per_oz if snap else None,
        "gold_cny_per_gram_spot": round(snap.spot_cny_per_gram, 2) if snap else None,
        "USDCNY": snap.usdcny_rate if snap else None,
        "AUDCNY": _safe_close("AUDCNY=X"),
        "NDQ_AX": _safe_close("NDQ.AX"),
        "VIX": _safe_close("^VIX"),
        "TNX": _safe_close("^TNX"),
    }


@_tool(annotations=_RO)
def what_if(
    symbol: Annotated[str, Field(description="yfinance ticker held or tracked by the user, e.g. 'NDQ.AX', 'GC=F', '510300.SS'.")],
    pct: Annotated[Optional[float], Field(description="Hypothetical percent change, e.g. -10 for a 10% drop. Provide exactly one of pct or price.")] = None,
    price: Annotated[Optional[float], Field(description="Hypothetical absolute target price (alternative to pct).")] = None,
) -> Dict[str, Any]:
    """Simulate portfolio P&L for a hypothetical price move: "what happens to
    my portfolio if <symbol> moves ±pct% / reaches <price>". Pure arithmetic
    over current holdings — no LLM call, instant, free.

    Use when the user asks scenario questions like "if the Nasdaq drops 10%,
    how much do I lose". Provide exactly one of `pct` or `price`.

    Args:
        symbol: yfinance ticker held or tracked by the user (e.g. "NDQ.AX",
            "GC=F", "510300.SS").
        pct: Hypothetical percent change, e.g. -10 for a 10% drop.
        price: Hypothetical absolute target price (alternative to pct).

    Returns:
        Object with the position's simulated value change and the resulting
        portfolio-level P&L delta.
    """
    _check_advisory()
    from openinvest.services.skill_views import build_what_if_view
    return build_what_if_view(symbol=symbol, pct=pct, price=price)


@_tool(annotations=_RO)
def rebalance_plan(
    mode: Annotated[Literal["cash_only", "sell_to_rebalance", "hybrid"], Field(description="cash_only: buy underweights with cash above the target cash ratio, never sell. hybrid (default): use that cash first, sell overweights only to cover the shortfall. sell_to_rebalance: sell every overweight back to target and buy underweights with the proceeds plus spare cash.")] = "hybrid",
    band_pct: Annotated[float, Field(description="Drift band in percentage points (default 5): holdings within ±band of target are left alone.", ge=0, le=100)] = 5,
    target_vol: Annotated[Optional[float], Field(description="Target annual volatility as a fraction (0.10 = 10%). Scales the current portfolio and requires fee_bps.", ge=0)] = None,
    fee_bps: Annotated[Optional[float], Field(description="Estimated transaction cost per side in basis points, e.g. 10 = 0.1%.", ge=0, lt=10000)] = None,
    frequency: Literal["daily", "weekly"] = "daily",
    shrinkage: Annotated[float, Field(description="Fraction of sample covariance shrunk toward its diagonal.", ge=0, le=1)] = 0.0,
) -> Dict[str, Any]:
    """Compute a rebalance list against the target allocation in strategy.md:
    what to BUY / SELL, how much, in whole lots, and why. Only produces the
    list, places no order — the human executes. No LLM call.

    Use when the user asks "do I need to rebalance", "how far am I from my
    target allocation" or "what should I buy/sell to get back on target".
    Per-asset targets come from `target_assets[].target_pct` in strategy.md;
    assets without one split `target_allocation_stock` equally
    (`target_source: "equal_split"`). Lot sizes: A-shares 100, convertible
    bonds 10, off-exchange funds by amount, HK/others 1 (HK lot size is
    unknown — see `lot_note`).

    Args:
        mode: "cash_only" | "sell_to_rebalance" | "hybrid" (default).
        band_pct: Drift band in percentage points, default 5.

    Returns:
        `rows` (per target asset: current_pct / target_pct / drift_pct /
        action BUY|SELL|NONE / amount in base currency / units / reason),
        `totals` (cash_after, turnover, n_trades), `unmanaged` holdings,
        `warnings`; or {"status": "error", "error": ...}.
        With target_vol, the target scales current exposures. Compare risk.theoretical
        and risk.achievable for the annual volatility before and after projecting the
        permitted trades, lot sizes, settlement currencies and fees. A configured
        sell_fee_pct overrides fee_bps for that sale. The result includes the market
        and account snapshot. Insufficient common observations return coverage details.
    """
    _check_advisory()
    from openinvest.services.rebalance_plan import build_rebalance_plan
    return build_rebalance_plan(mode=mode, band_pct=band_pct, target_vol=target_vol, fee_bps=fee_bps,
                                frequency=frequency, shrinkage=shrinkage)


@_tool(annotations=_RO)
def user_action_plan(research_bundle_ref: _ResearchRef = None) -> Dict[str, Any]:
    """Show the account's current action plan with whole-lot quantities, costs, risk
    before and after the proposed trades, and plain-language reasons or blockers.
    This is a preview and places no orders.
    """
    _check_advisory()
    from openinvest.services.action_plan import build_action_plan
    return build_action_plan(research_bundle_ref=research_bundle_ref)


@_tool(annotations=_RO)
def user_alpha_scoreboard(
    days: Annotated[int, Field(ge=1, le=3650, description="Decision lookback in calendar days.")] = 90,
    window_days: Literal[1, 7, 30] = 30,
) -> Dict[str, Any]:
    """Compare the net result of following each recommendation, the user's reported
    or confirmed action, and passive holding over the same window. Read results by
    evidence level. Missing observations and immature windows carry no implied return.
    """
    _check_advisory()
    from openinvest.services.user_alpha import user_alpha_scorecard
    return user_alpha_scorecard(days=days, window_days=window_days)


@_tool(annotations=_RO)
def discipline() -> Dict[str, Any]:
    """Get the committee's discipline ledger: how often it chose inaction
    (HOLD ratio), how many impulsive user trades its rules intercepted, and
    the counterfactual money saved/lost by those interventions (ADR-023:
    the system's proven value is discipline and transparency, not alpha).

    Use when the user asks "what has the committee blocked" or "is this tool
    actually helping". Read-only.

    Returns:
        Object with `summary` (structured stats) and `markdown` (the same
        ledger pre-rendered for direct display to the user).
    """
    _check_advisory()
    from openinvest.services.discipline import discipline_summary, render_discipline_md
    s = discipline_summary()
    return {"summary": s, "markdown": render_discipline_md(s)}


@_tool(annotations=_RO)
def decisions(
    days: Annotated[int, Field(description="Look-back window in days.", ge=1)] = 90,
    symbol: Annotated[Optional[str], Field(description="Only this ticker (case-insensitive), e.g. 'GC=F'.")] = None,
    verdict: Annotated[Optional[str], Field(description="Only this verdict, e.g. 'ACCUMULATE', 'HOLD', 'TRIM'.")] = None,
    limit: Annotated[int, Field(description="Max decisions listed, newest first; 0 = all.", ge=0)] = 20,
) -> Dict[str, Any]:
    """List recommendations with their explicit user feedback, execution evidence and outcomes.

    Filters apply to the full summary. The list returns the newest `limit` records
    (0 for all). Adoption is the share of accepted or partially accepted responses
    among directional recommendations explicitly accepted, partially accepted or
    declined. See feedback_counts and execution_evidence_counts for every category.
    """
    _check_advisory()
    from openinvest.core.decision_ledger import decisions_view
    return decisions_view(days=days, symbol=symbol, verdict=verdict, limit=limit)


@_tool(annotations=_RO)
def explain_decision(
    decision_id: Annotated[str, Field(description="Decision UUID from decisions, or an unambiguous legacy <date>/<symbol>.")],
) -> Dict[str, Any]:
    """Get the full reasoning behind one committee verdict: the complete
    4-role debate transcript with the CIO memo, plus the path-probability
    snapshot the CIO saw at decision time.

    Use when the user asks "why was today's verdict HOLD" or wants to audit
    a past decision. Read-only.

    Args:
        decision_id: The identifier returned by `decisions`.

    Returns:
        Object with verdict, confidence (the CIO's self-reported number, kept
        for the record), `confidence_lookup` (show this to the user instead:
        how similar verdicts (live + paper fleet) turned out 30 days later), alloc_cny,
        `transcript_markdown` (render this to the user), and `path_snapshot`
        (may be null).
    """
    from openinvest.core.decision_ledger import explain_decision as _explain
    return _explain(decision_id)


# ---------- 决策账本写 ----------

@_tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=True,idempotentHint=True))
def record_balance_observation(
    reference_symbol: Annotated[str,Field(description="Existing tracked position. A quote proxy is not automatically the native instrument.")],
    as_of: Annotated[str,Field(description="Timezone-aware time of the reported balance, separate from today's server receipt time.")],
    source_text: Annotated[str,Field(description="Original client statement or description of the source. Never reconstruct it from an Agent's old summary.")],
    source_locator: Annotated[str,Field(description="Source locator text or JSON object as text. This records client provenance; it does not claim broker verification.")],
    idempotency_key: Annotated[str,Field(min_length=1,max_length=200,description="Reuse the same key and unchanged facts when retrying.")],
    reported_value: Optional[float]=None,value_currency: Optional[str]=None,
    reported_quantity: Optional[float]=None,quantity_unit: Optional[str]=None,native_instrument: Optional[str]=None,
    reported_cost: Optional[float]=None,cost_currency: Optional[str]=None,
) -> Dict[str,Any]:
    """Record independent value, native quantity or per-native-unit average cost observations.

    No value-to-quantity conversion, cash movement, inferred fill or historical
    return approval. Historical/mismatched evidence stays audit-only. Invoke
    only for facts the client actually supplied, with its original as-of time.
    """
    _check_advisory()
    from openinvest.services.balance_observations import record_observation
    locator=source_locator
    if source_locator.strip().startswith('{'):
        try:locator=json.loads(source_locator)
        except ValueError:raise ValueError('source_locator_json_invalid')
    return record_observation(_pm(),reference_symbol,as_of=as_of,source_text=source_text,source_locator=locator,
        idempotency_key=idempotency_key,reported_value=reported_value,value_currency=value_currency,
        reported_quantity=reported_quantity,quantity_unit=quantity_unit,native_instrument=native_instrument,
        reported_cost=reported_cost,cost_currency=cost_currency)

@_tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,idempotentHint=False))
def collect_news(since: Annotated[Optional[str],Field(description="Explicit initial source window start, timezone-aware ISO time; omit only to resume existing coverage.")]=None) -> Dict[str,Any]:
    """Capture fixed news providers and durable per-source coverage, without a model call.

    Capture is not proof of source truth or completed normalization. Incomplete
    windows remain pending; never infer a quiet market from this failure.
    """
    _check_advisory()
    from openinvest.services.news_collection import collect
    try:return collect(since=since)
    except (ValueError,OSError):return {"status":"error","reason":"source_collection_or_state_unavailable","model_calls":0}


@_tool(annotations=_RO)
def event_history(hours: Annotated[int,Field(ge=1,description="Current qualified-event lookback hours.")]=48,
                  limit: Annotated[int,Field(ge=1,le=1000,description="Maximum returned qualified events.")]=100) -> Dict[str,Any]:
    """Read qualified current events and source evidence. This is not a scan watermark or a duplicate veto."""
    _check_advisory()
    from openinvest.services.skill_views import build_event_history_view
    return build_event_history_view(hours=hours,limit=limit)


@_tool(annotations=_RO)
def kb_search(
    query: Annotated[str, Field(description="Search query over the openInvest OKF Knowledge Base Wiki.")],
    symbols: Annotated[Optional[List[str]], Field(description="Optional asset symbols to boost and filter by.")] = None,
    role: Annotated[Optional[Literal["macro", "quant", "risk", "cio"]], Field(description="Optional 4-role isolation filter.")] = None,
    top_k: Annotated[int, Field(ge=1, le=50, description="Maximum number of KB hits to return.")] = 8,
) -> Dict[str, Any]:
    """Search the compiled openInvest OKF Knowledge Base Wiki (`memory/kb/`) with optional role isolation."""
    _check_advisory()
    from openinvest.services.kb_export import search_kb
    hits = search_kb(query, symbols=tuple(symbols or ()), role=role, top_k=top_k)
    return {"status": "ok", "count": len(hits), "hits": hits}


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def kb_ingest_note(
    title: Annotated[str, Field(description="Page title for the ingested knowledge note.")],
    content: Annotated[str, Field(description="Markdown body content of the knowledge note.")],
    doc_type: Annotated[Literal["kb-ticker", "kb-accuracy", "kb-lesson", "kb-report", "kb-theme"], Field(description="OKF document type.")] = "kb-report",
    symbols: Annotated[Optional[List[str]], Field(description="Optional related asset symbols.")] = None,
    tags: Annotated[Optional[List[str]], Field(description="Optional tags.")] = None,
    visibility: Annotated[Literal["public_macro", "public_asset", "private_portfolio"], Field(description="4-role isolation visibility scope.")] = "public_asset",
    published_at: Optional[str] = None,
    source_url: str = "",
) -> Dict[str, Any]:
    """Ingest a research note, theme brief, or post-mortem lesson into the openInvest OKF Wiki (`memory/kb/`)."""
    _check_advisory()
    from openinvest.services.kb_export import ingest_note
    return ingest_note(
        title,
        content,
        doc_type=doc_type,
        symbols=tuple(symbols or ()),
        tags=tuple(tags or ()),
        visibility=visibility,
        published_at=published_at,
        source_url=source_url,
    )


@_tool(annotations=_RO)
def radar_brief(
    symbols: Annotated[Optional[List[str]], Field(description="Optional asset symbols to focus and cross-score.")] = None,
    role: Annotated[Optional[Literal["macro", "quant", "risk", "cio"]], Field(description="Optional 4-role isolation filter.")] = None,
    window_hours: Annotated[Optional[int], Field(ge=1, le=720, description="Lookback window in hours.")] = None,
    top_k: Annotated[Optional[int], Field(ge=1, le=50, description="Maximum topics to return.")] = None,
) -> Dict[str, Any]:
    """Read deduplicated TrendRadar + calendar.yml hot-topic brief with optional private cross-scoring."""
    _check_advisory()
    from openinvest.services.radar_adapter import build_radar_brief
    return build_radar_brief(
        symbols=symbols,
        role=role,
        window_hours=window_hours,
        top_k=top_k,
    )


@_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True))
@_ledger_errors
def get_discovery_radar(
    signal_types: Optional[List[Literal["form4_cluster"]]] = None,
    min_score: Annotated[int, Field(strict=True, ge=2, le=100)] = 2,
    as_of: Optional[str] = None,
    window_days: Annotated[int, Field(strict=True, ge=1, le=90)] = 7,
    min_cap_usd: Optional[Annotated[int, Field(strict=True, ge=1)]] = None,
    max_cap_usd: Optional[Annotated[int, Field(strict=True, ge=1)]] = None,
) -> Dict[str, Any]:
    """查本地 Form 4，按独立买家计分。as_of 须带时区。美元市值下限含、上限不含，排除缺失或超过 24 小时的快照。

    同一发行人代码冲突时 symbol 为空，详见 reported_symbols。启用市值筛选后单列此类信号。只读，不联网。
    """
    _check_advisory()
    from openinvest.services.discovery_radar import get_discovery_radar as query

    return query(signal_types, min_score, as_of=as_of, window_days=window_days,
                 min_cap_usd=min_cap_usd, max_cap_usd=max_cap_usd)


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False))
@_ledger_errors
def discover_supply_chain(
    theme: Annotated[str, Field(min_length=1, max_length=200, description="Supply-chain theme to search in SEC filings.")],
    exclude_watchlist: Annotated[bool, Field(
        strict=True, description="Filter current holdings and targets for live searches only. "
        "Historical searches return unfiltered candidates and report unavailable_as_of if requested."
    )] = True,
    max_candidates: Annotated[int, Field(strict=True, ge=1, le=25)] = 10,
    as_of: Annotated[Optional[str], Field(
        description="Eastern filing date (inclusive) or ISO timestamp with a time zone (completed Eastern filing days)."
    )] = None,
) -> Dict[str, Any]:
    """Find US-listed candidates with SEC filing evidence and a handoff to the four-role committee.

    When candidates are found, attempts to append a local audit snapshot to db/supply-chain-discovery.sqlite3.
    Requires OPENINVEST_SEC_USER_AGENT with an application identifier and a monitored contact email address.
    """
    _check_advisory()
    from openinvest.services.supply_chain_discovery import discover_supply_chain as discover

    return discover(theme, exclude_watchlist=exclude_watchlist, max_candidates=max_candidates, as_of=as_of)


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def record_execution(
    decision_id: Annotated[str, Field(description="Decision UUID, or an unambiguous legacy <date>/<symbol>.")],
    executed: Annotated[bool, Field(strict=True, description="True for a reported trade. False when the user confirms retaining the position without trading on this decision. For intent alone use record_feedback.")],
    reason: Optional[str] = None,
    trade_ids: Annotated[Optional[List[StrictInt | StrictStr]], Field(description="Explicit trades.db IDs or history:<index> references.")] = None,
    context_id: Optional[str] = None,
    idempotency_key: Annotated[Optional[str], Field(description="Reuse for retries of this same report.")] = None,
    fill_status: Optional[FillStatus] = None,
    plan_ref: Annotated[Optional[str], Field(description="Exact plan_ref from the proposed row shown to the user.")] = None,
    reported_fills: Annotated[list[ReportedFill] | None, Field(description="User-reported fills in this instrument, as an alternative to linked ledger trade IDs. These record evidence for scoring only.")] = None,
) -> Dict[str, Any]:
    """Record an execution report. Omit fill_status when the extent of the fill is unknown.
    The ledger derives evidence strength from linked trades. Use record_feedback for intent.
    """
    _check_advisory()
    from openinvest.core.decision_ledger import record_execution as _rec
    return _rec(decision_id, executed, reason=reason, trade_ids=trade_ids, context_id=context_id,
                idempotency_key=idempotency_key, fill_status=fill_status, plan_ref=plan_ref, reported_fills=reported_fills)


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def record_feedback(
    decision_id: Annotated[str, Field(description="Decision UUID, or an unambiguous legacy <date>/<symbol>.")],
    feedback_status: FeedbackStatus,
    reason: Optional[FeedbackReason] = None,
    context_id: Optional[str] = None,
    display_confirmed: Annotated[Optional[StrictBool], Field(description="Whether display to the user was verified. Omit if unknown.")] = None,
    idempotency_key: Annotated[Optional[str], Field(description="Reuse for retries. Use a new key for a correction.")] = None,
    plan_ref: Annotated[Optional[str], Field(description="Exact plan_ref from the proposed row shown to the user.")] = None,
) -> Dict[str, Any]:
    """Record the user's response to a recommendation independently of any execution."""
    _check_advisory()
    from openinvest.core.decision_ledger import record_feedback as _rec
    return _rec(decision_id, feedback_status, reason=reason, context_id=context_id,
                display_confirmed=display_confirmed, idempotency_key=idempotency_key, plan_ref=plan_ref)


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def ingest_event(
    title: Annotated[str, Field(description="Headline of the news item.")],
    url: Annotated[str, Field(description="Publisher URL or backend-issued source locator from pending_news. A snapshot locator requires binding to this instance's captured original.")],
    snippet: Annotated[str, Field(description="Original source excerpt copied verbatim; keep your interpretation in one_line_claim and assessed labels.")] = "",
    source: Annotated[str, Field(description="Publisher name (e.g. 'Reuters') — the news outlet.")] = "",
    published_at: Annotated[Optional[str], Field(description="ISO 8601 publication time, if known.")] = None,
    ingested_by: Annotated[str, Field(description="Your own agent identity (e.g. 'hermes') for provenance; distinct from source.")] = "host-agent",
    one_line_claim: Annotated[Optional[str], Field(description="Your one-sentence factual summary. Fill this (plus stance and severity) to ingest without any backend model — preferred.")] = None,
    stance: Annotated[Optional[str], Field(description="For the holdings: 'risk', 'opportunity' or 'neutral'. Required with one_line_claim.")] = None,
    severity: Annotated[Optional[str], Field(description="'low', 'mid' or 'high'. Required with one_line_claim.")] = None,
    event_type: Annotated[Optional[str], Field(description="e.g. 'macro', 'policy', 'earnings', 'geopolitics', 'commodity', 'other'.")] = None,
    affected_symbols: Annotated[Optional[List[str]], Field(description="yfinance tickers the event materially affects, e.g. ['GC=F'].")] = None,
    entities: Annotated[Optional[List[str]], Field(description="Key entities (countries, companies, central banks), lowercase.")] = None,
    source_snapshot_id: Annotated[Optional[str], Field(description="Exact pending_news source snapshot to bind. Original source fields remain immutable; labels are your interpretation.")] = None,
    release_comparison: Annotated[ReleaseComparison | None, Field(
        description="With a normalized claim, copy the reported actual and prior consensus for the same metric, "
        "period and unit from the source. Include guidance only when the issuer also compares its new and "
        "previous guidance for the same period. Each quote must contain both original values."
    )] = None,
) -> Dict[str, Any]:
    """Feed a finance news item you (the host agent) found into the event
    ledger, graded and mapped to affected symbols, stored for committee RAG
    recall.

    Preferred: normalize it yourself — pass `one_line_claim`, `stance`,
    `severity` (and ideally `affected_symbols`). The backend then only
    validates and stores it; no backend model is involved. Without those
    fields the backend model normalizes it, which fails when the backend runs
    keyless (agent mode) — you get an error telling you which fields to add.

    You have far better search reach than the self-hosted crawler (including
    Chinese-language sources) — proactively feed news relevant to the user's
    holdings, especially A-share/regional coverage the crawler misses.
    Identical source snapshots are idempotent. Material corrections retain
    versions; a shared topic or URL never proves a correction is duplicate.
    Structured input needs no backend LLM key and grants no learning permission.

    Args:
        title: Headline of the news item.
        url: Canonical source URL (also the dedup key).
        snippet: Short excerpt or summary of the article body.
        source: Publisher name (e.g. "Reuters") — the news outlet.
        published_at: ISO 8601 publication time, if known.
        ingested_by: Your own agent identity (e.g. "hermes") for provenance;
            distinct in meaning from `source`.

    Returns:
        Ingestion result with the normalized event id(s), dedup status, and
        `committee_task_id` — set when a new holding-relevant event (severity
        ≥ mid, non-neutral) triggered a rate-limited committee re-run. In
        agent mode it is "queued:<id>": the re-run waits for you in
        `pending_committees`. This tool is disabled in advisory mode.
    """
    _check_advisory()
    from openinvest.services.event_ingest import ingest_events
    return ingest_events([{"title": title, "url": url, "snippet": snippet,
                           "source": source, "published_at": published_at,
                           "one_line_claim": one_line_claim, "stance": stance, "severity": severity,
                           "event_type": event_type, "affected_symbols": affected_symbols,
                           "entities": entities,"source_snapshot_id":source_snapshot_id,
                           "release_comparison": release_comparison.model_dump(exclude_none=True)
                           if release_comparison is not None else None}],
                         ingested_by=ingested_by)


@_tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,idempotentHint=True))
def source_snapshot(snapshot_id: Annotated[str,Field(description="Exact source_snapshot_id from this instance's pending_news or event provenance.")]) -> Dict[str,Any]:
    """Read the immutable original input and acquisition proof for one source version.

    A backend_snapshot locator identifies a captured API item, not an upstream
    webpage. Source capture alone does not prove truth, independence or learning eligibility.
    """
    _check_advisory()
    from openinvest.services.news_collection import source_snapshot as load
    try:return {"status":"ok",**load(snapshot_id)}
    except (ValueError,OSError) as exc:return {"status":"unavailable","reason":str(exc)}


@_tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,idempotentHint=True))
def committee_review(context_id: Annotated[str,Field(description="Exact context_id for this ledger's previously submitted draft.")]) -> Dict[str,Any]:
    """Retrieve unchanged original transcript and issued verification packet; never completes work."""
    _check_advisory()
    from openinvest.services.reasoning_review import submitted_review
    from openinvest.core.memory_store import MemoryStore
    try:return submitted_review(MemoryStore().root,context_id)
    except (ValueError,OSError,KeyError,TypeError):return {"status":"unavailable","reason":"bound_review_retrieval_failed","current_advice_valid":False}


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def pending_news(
    limit: Annotated[int, Field(description="Max items to return.", ge=1, le=100)] = 30,
    dismiss_urls: Annotated[Optional[List[str]], Field(description="Legacy version-limited dismissal; ambiguous multi-version URLs require dismiss_source_ids instead.")] = None,
    dismiss_source_ids: Annotated[Optional[List[str]], Field(description="Exact source_snapshot_id values reviewed as irrelevant; future corrections remain eligible.")] = None,
    include_expired: Annotated[bool,Field(description="Expose preserved unfinished versions older than 48h for explicit source verification/recovery.")] = False,
) -> Dict[str, Any]:
    """News the backend fetched but did not normalize because reasoning is
    delegated to you (agent mode). For each relevant item call `ingest_event`
    with `one_line_claim` / `stance` / `severity` / `affected_symbols`; pass
    the irrelevant ones back here as `dismiss_urls`. Items leave the queue once
    ingested or dismissed, and expire after 48h.
    """
    _check_advisory()
    from openinvest.services.agent_queue import pending_news as _pending
    return _pending(limit=limit, dismiss_urls=dismiss_urls or [],dismiss_source_ids=dismiss_source_ids or [],include_expired=include_expired)


# 不标幂等：每调一次都往当天 daily 记录追加一段委员会摘要
@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False))
def daily_report() -> Dict[str, Any]:
    """Assemble today's daily report (portfolio, verdicts, performance,
    holdings digest) and return it as `full_report` Markdown for you to deliver.

    Agent mode (keyless backend): run prepare_committee → roles →
    submit_committee for every target asset FIRST; this tool then only reads
    today's submitted verdicts — nothing is re-run by a backend model. Assets
    without a submitted verdict are listed in `missing_verdicts`: treat any
    entry there as a failure and report it. Backend mode: runs the backend
    committee itself (needs a backend LLM key, takes minutes).
    """
    _check_advisory()
    from openinvest.jobs.daily_report import run
    return json.loads(json.dumps(run(send_email=False, include_report=True),
                                 ensure_ascii=False, default=str))


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def pending_committees() -> Dict[str, Any]:
    """Committee re-runs that events or price moves requested while reasoning
    is delegated to you (agent mode). For each item run `prepare_committee`,
    the roles, then `submit_committee`; an item is done once a newer verdict
    for that symbol is submitted. Requests expire after 24h.
    """
    _check_advisory()
    from openinvest.services.agent_queue import pending_committees as _pending
    return _pending()


# ---------- 新闻源管理（用户级额外源，INVEST_HOME/rss_feeds.yml） ----------

@_tool(annotations=_RO)
def news_sources() -> Dict[str, Any]:
    """List the news feed sources the crawler pulls from: the built-in default
    feeds plus user-added extra feeds. Extra feeds can be added/removed with
    add_news_source / remove_news_source; defaults are fixed.

    Use when someone asks "what news sources do you follow" or before
    adding/removing a source.
    """
    from openinvest.services.news_sources.rss_feed import (
        MAX_EXTRA_FEEDS, load_default_feeds, load_extra_feeds)
    return {"default": load_default_feeds(), "extra": load_extra_feeds(),
            "max_extra": MAX_EXTRA_FEEDS}


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
async def add_news_source(
    name: Annotated[str, Field(description="Short slug for the feed, [a-z0-9_] (e.g. 'wsj_markets').")],
    url: Annotated[str, Field(description="RSS/Atom feed URL (a real feed, not a webpage).")],
) -> Dict[str, Any]:
    """Add an RSS/Atom feed to the crawler's source list. The URL must be
    http(s) on a public host (fetched directly, not via HTTP(S)_PROXY), and is
    live-probed before saving — a URL that doesn't parse as a feed is rejected.
    Idempotent: re-adding an existing URL returns the existing entry. Capped so
    the list can't grow unbounded.

    Use when someone says "follow <site>'s news" / "加个新闻源".
    """
    import anyio

    from openinvest.services.news_sources.rss_feed import add_extra_feed
    try:
        # probe 是网络 IO：放 worker 线程，不让 sync 工具占住 MCP 事件循环（同实例其他调用照常响应）
        return {"status": "ok", **await anyio.to_thread.run_sync(add_extra_feed, name, url)}
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def remove_news_source(
    key: Annotated[str, Field(description="Feed name or URL to remove (extra feeds only; defaults can't be removed).")],
) -> Dict[str, Any]:
    """Remove a user-added news feed by name or URL. Built-in default feeds
    cannot be removed."""
    from openinvest.services.news_sources.rss_feed import remove_extra_feed
    removed = remove_extra_feed(key)
    if removed:
        return {"status": "ok", "removed": key}
    return {"status": "error", "error": f"额外源里没有 {key!r}（默认源不可删，news_sources 可查清单）"}


# ---------- 持仓写（与 CLI / REST 共享 PortfolioManager，fcntl 锁保证一致） ----------

@_tool(annotations=_MONEY)
def buy(
    symbol: Annotated[str, Field(description=(
        "yfinance ticker, e.g. 'AAPL', '510300.SS'. Gold is 'GC=F' and must be booked per gram in CNY: "
        "units = grams, price = CNY/gram, currency='CNY', kind='metal', unit_label='克' "
        "(USD/oz bookings are rejected)."))],
    units: Annotated[float, Field(description="Quantity bought; must be > 0.", gt=0)],
    price: Annotated[float, Field(description="Execution price per unit, in `currency`.", gt=0)],
    currency: Annotated[Optional[str], Field(description=(
        "Currency of `price`, e.g. 'CNY', 'USD', 'AUD'. Omit to use the existing position's "
        "currency (CNY for a new position); a different currency than the position's is rejected."))] = None,
    kind: Annotated[str, Field(description="Asset kind tag: 'equity', 'etf', 'metal' (gold), 'crypto', 'bond', 'fund', 'other'.")] = "equity",
    unit_label: Annotated[str, Field(description="Human display label for units (default '股', i.e. shares).")] = "股",
    existing_position: Annotated[bool, Field(description=(
        "Not supported on buy. For a position held before using openInvest call "
        "`record_existing_position`; passing true here returns an error instead of deducting cash."))] = False,
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a buy in the local ledger: adds to an existing position with
    weighted-average cost, or opens a new position for an unseen symbol.
    This bookkeeps a trade the user already placed with their broker —
    openInvest never places real orders.

    Confirm symbol, units, and price with the user before calling; this
    moves ledger cash. A position the user already held before using
    openInvest is not a purchase: record it with `record_existing_position`.
    Off-exchange China mutual funds (`FUND:<6 digits>`) settle T+1 or later
    at the NAV of the pricing day: use `place_fund_order` +
    `confirm_fund_order` instead (buy books them as instantly filled and
    total assets dip by the amount until the real confirmation).

    Args:
        symbol: yfinance ticker (e.g. "AAPL", "510300.SS"). Gold = "GC=F", booked in
            CNY per gram only (units = grams, currency "CNY", kind "metal", unit_label "克").
        units: Quantity bought; must be > 0.
        price: Execution price per unit, in `currency`.
        currency: Currency of `price`; omitted = the existing position's currency (CNY if new).
        kind: Asset kind tag: "equity", "etf", "metal" (gold), "crypto", "bond", "fund", "other".
        unit_label: Human display label for units (default "股", i.e. shares).
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Updated position summary, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    # 显式接住这个名字：FastMCP 会静默丢掉未声明参数，照 CLI --existing-position 类推的调用会被当普通买入扣现金
    if existing_position:
        return {"status": "error", "error": "buy 不登记已有持仓（会扣现金）；请改用 record_existing_position。"}
    try:
        return _pm().buy(symbol=symbol, units=units, price=price, currency=currency,
                         kind=kind, unit_label=unit_label, source="mcp",
                         idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


# 独立工具而不是 buy 的参数：老 server 会静默丢掉不认识的参数 → buy(existing_position=true)
# 在老版本上照样扣现金。独立工具在老 server 上直接报 Unknown tool，宁可失败也不扣错钱。
@_tool(annotations=_MONEY)
def record_existing_position(
    symbol: Annotated[str, Field(description=(
        "yfinance ticker, e.g. 'AAPL', '510300.SS'. Gold is 'GC=F' and must be booked per gram in CNY: "
        "units = grams, price = CNY/gram, currency='CNY', kind='metal', unit_label='克' "
        "(USD/oz bookings are rejected)."))],
    units: Annotated[float, Field(description="Quantity held; must be > 0.", gt=0)],
    price: Annotated[float, Field(description="Average cost per unit, in `currency`.", gt=0)],
    currency: Annotated[Optional[str], Field(description=(
        "Currency of `price`, e.g. 'CNY', 'USD', 'AUD'. Omit to use the existing position's "
        "currency (CNY for a new position); a different currency than the position's is rejected."))] = None,
    kind: Annotated[str, Field(description="Asset kind tag: 'equity', 'etf', 'metal' (gold), 'crypto', 'bond', 'fund', 'other'.")] = "equity",
    unit_label: Annotated[str, Field(description="Human display label for units (default '股', i.e. shares).")] = "股",
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a position the user already held before using openInvest
    (onboarding backfill) WITHOUT touching ledger cash. History is marked
    `funding_source: external_funding`, `source: mcp:existing_position`.

    Only for positions that `status` does not list yet — calling it for a
    symbol already there adds the units again (double count). A new purchase
    paid from ledger cash is `buy`. Does not add the symbol to the tracked
    list; use `track_asset` for committee coverage.

    Args:
        symbol: yfinance ticker (e.g. "AAPL", "510300.SS"). Gold = "GC=F", booked in
            CNY per gram only (units = grams, currency "CNY", kind "metal", unit_label "克").
        units: Quantity held; must be > 0.
        price: Average cost per unit, in `currency`.
        currency: Currency of `price`; omitted = the existing position's currency (CNY if new).
        kind: Asset kind tag: "equity", "etf", "metal" (gold), "crypto", "bond", "fund", "other".
        unit_label: Human display label for units (default "股", i.e. shares).
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Updated position summary, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().buy(symbol=symbol, units=units, price=price, currency=currency,
                         kind=kind, unit_label=unit_label,
                         source="mcp:existing_position", source_type="external_funding",
                         idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
@_ledger_errors
def delete_holding(
    symbol: Annotated[StrictStr, Field(min_length=1, max_length=64, description="Exact ticker or its ledger alias.")],
    confirm: Annotated[StrictBool, Field(description="False previews the row. True authorizes deletion.")],
    reason: Annotated[Optional[StrictStr], Field(max_length=512, description="Optional private audit note.")] = None,
    idempotency_key: Annotated[Optional[StrictStr], _IDEM_FIELD] = None,
) -> dict[str, Any]:
    """Delete a mis-entered holding row, including one with a positive balance.

    This is a ledger correction. Cash and past trade records are retained. Pending
    fund orders must be confirmed or cancelled before deletion can succeed.
    """
    _check_advisory()
    from openinvest.core.portfolio_manager import HoldingDeletionError, MemoryNotInitialized

    if type(confirm) is not bool:
        return {"status": "error", "reason": "confirm_must_be_boolean"}
    if reason is not None and (not isinstance(reason, str) or len(reason) > 512):
        return {"status": "error", "reason": "invalid_reason"}
    try:
        pm = _pm()
        if confirm is False:
            return pm.preview_delete_holding(symbol)
        return pm.delete_holding(symbol, force=True, source="mcp", reason=reason.strip() if reason else None,
                                 idempotency_key=idempotency_key)
    except MemoryNotInitialized:
        return {"status": "needs_setup", "reason": "ledger_not_initialized"}
    except HoldingDeletionError as exc:
        return {"status": "error", "reason": exc.reason}


@_tool(annotations=_MONEY)
@_ledger_errors
def import_holdings(
    rows: Annotated[Optional[list[dict[str, Any]]], Field(
        max_length=MAX_IMPORT_ROWS,
        description="Holding records with symbol, positive finite units and optional avg_cost, cost_currency, kind, unit_label, channel, display_name.",
    )] = None,
    csv_text: Annotated[Optional[StrictStr], Field(
        max_length=MAX_IMPORT_BYTES, description="Pasted comma-separated text with the same column names and a header row.",
    )] = None,
    dry_run: Annotated[StrictBool, Field(description="True previews the import. Explicit false commits the import.")] = True,
    idempotency_key: Annotated[Optional[StrictStr], _IDEM_FIELD] = None,
) -> dict[str, Any]:
    """Preview or add existing positions using exactly one of rows or literal CSV text.

    Input is limited to 500 rows and 256 KiB of UTF-8. The preview shows proposed
    additions, conflicts with existing or repeated symbols and row validation errors.
    A valid confirmed import adds only missing symbols and preserves cash. Validation
    errors reject the entire write. Check skipped_zero_units before reconciling
    an existing zero balance. File and URL arguments are unsupported.
    """
    _check_advisory()
    from openinvest.core.portfolio_manager import MemoryNotInitialized
    from openinvest.services.holdings_import import HoldingsInputError, commit_parsed, parse_import_rows

    if type(dry_run) is not bool:
        return {"status": "error", "reason": "dry_run_must_be_boolean", "committed": False}
    try:
        parsed, errors = parse_import_rows(rows, csv_text)
    except HoldingsInputError as exc:
        return {"status": "error", "reason": str(exc), "committed": False}
    try:
        pm = _pm()
    except MemoryNotInitialized:
        return {"status": "needs_setup", "reason": "ledger_not_initialized", "committed": False, "errors": errors}

    preview = dry_run or bool(errors)
    summary = commit_parsed(pm, parsed, dry_run=preview, idempotency_key=idempotency_key)
    if summary.get("status") == "duplicate":
        return {**summary, "committed": False, "dry_run": dry_run}
    failed = bool(errors) or summary.get("status") == "validation_failed"
    return {
        "status": "validation_failed" if failed else ("preview" if dry_run else "ok"),
        "dry_run": dry_run, "committed": not dry_run and not failed, "errors": errors,
        **({"skipped_zero_units": summary["skipped_zero_units"]} if "skipped_zero_units" in summary else {}),
        **{key: summary[key] for key in ("added_rows", "added_holdings", "skipped_holdings")},
    }


@_tool(annotations=_MONEY)
def sell(
    symbol: Annotated[str, Field(description="yfinance ticker of an existing holding.")],
    units: Annotated[float, Field(description="Quantity sold; must be > 0.", gt=0)],
    price: Annotated[float, Field(description="Execution price per unit, in the holding's cost currency.", gt=0)],
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a sell in the local ledger: reduces the position's units
    (average cost unchanged) and credits cash in the holding's cost
    currency. Bookkeeps a trade already executed at the user's broker —
    openInvest never places real orders.

    Confirm symbol, units, and price with the user before calling; this
    moves ledger cash.

    Args:
        symbol: yfinance ticker of an existing holding.
        units: Quantity sold; must be > 0.
        price: Execution price per unit, in the holding's cost currency.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Updated position summary, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    if units <= 0 or price <= 0:
        return {"status": "error", "error": "units and price must both be > 0"}
    try:
        return _pm().sell(symbol=symbol, units=units, price=price, source="mcp",
                          idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def deposit(
    currency: Annotated[str, Field(description="ISO-style currency code, e.g. 'CNY', 'USD', 'AUD'.")],
    amount: Annotated[float, Field(description="Amount to add; must be > 0.", gt=0)],
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a cash deposit into the ledger, in any currency. Bookkeeping
    only — no real payment system is connected.

    Args:
        currency: ISO-style currency code, e.g. "CNY", "USD", "AUD".
        amount: Amount to add; must be > 0.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Updated cash balances, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().deposit_cash(currency, amount, source="mcp", idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def withdraw(
    currency: Annotated[str, Field(description="ISO-style currency code, e.g. 'CNY', 'USD', 'AUD'.")],
    amount: Annotated[float, Field(description="Amount to remove; must be > 0.", gt=0)],
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a cash withdrawal from the ledger, in any currency. Fails if
    the balance is insufficient. Bookkeeping only — no real payment system
    is connected.

    Args:
        currency: ISO-style currency code, e.g. "CNY", "USD", "AUD".
        amount: Amount to remove; must be > 0.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Updated cash balances, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    if amount <= 0:
        return {"status": "error", "error": "amount must be > 0"}
    try:
        return _pm().withdraw_cash(currency, amount, source="mcp", idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


# ---------- 账本活动：分红 / 利息 / 费用 / 税 / 拆股 / 退回本金（ADR-027 PR2；写逻辑在 PortfolioManager.record_*）----------
# 同样是已发生事实的记账（不下单）；全部走 fcntl 锁 + 可选幂等键。interest 并入 record_dividend 的 kind、tax 并入
# record_fee 的 kind，少两个工具（工具面刻意克制）。

_DATE_FIELD = Field(description="Date the event happened, YYYY-MM-DD (default: today). Account performance books it on this date, so pass the real date when back-filling history.")


@_tool(annotations=_MONEY)
def record_dividend(
    amount: Annotated[float, Field(description="Gross amount before withholding tax (for kind='interest': the interest credited); must be > 0.", gt=0)],
    currency: Annotated[str, Field(description="Currency the cash was credited in, e.g. 'CNY', 'USD', 'AUD'.")],
    symbol: Annotated[Optional[str], Field(description="yfinance ticker the dividend belongs to (required for kind='dividend'; optional for interest = account-level).")] = None,
    kind: Annotated[Literal["dividend", "interest"], Field(description="'dividend' (default) or 'interest' (money-market / cash-account interest).")] = "dividend",
    tax_withheld: Annotated[float, Field(description="Tax already withheld at source (kind='dividend' only); cash credited = amount - tax_withheld.", ge=0)] = 0.0,
    reinvest: Annotated[bool, Field(description="DRIP: use the net cash to buy more of `symbol` (adds a second ledger row, source='drip'). The holding must exist and be in `currency`.")] = False,
    reinvest_price: Annotated[Optional[float], Field(description="Reinvestment price per unit. Omit to use the stored raw close for the date (run `backfill_raw_close` first).", gt=0)] = None,
    trade_date: Annotated[Optional[str], _DATE_FIELD] = None,
    note: Annotated[Optional[str], Field(description="Free-text note stored with the ledger row.")] = None,
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a dividend (or interest) the user already received: credits ledger
    cash by amount - tax_withheld, positions unchanged. It counts as account
    return (inside NAV), not as a deposit. Bookkeeping only — openInvest
    never moves money.

    Confirm symbol, gross amount, withholding tax, and the date with the
    user before calling; this moves ledger cash. A symbol that is neither held
    nor in the ledger is rejected (typo guard).

    Args:
        amount: Gross amount before withholding tax; must be > 0.
        currency: Currency of the cash credited.
        symbol: Ticker (required for dividends; optional for interest).
        kind: "dividend" (default) or "interest".
        tax_withheld: Tax withheld at source; credited cash = amount - tax_withheld.
        reinvest: DRIP — buy more `symbol` with the net amount.
        reinvest_price: Price per unit for the reinvestment (default: stored raw close).
        trade_date: YYYY-MM-DD the cash arrived (default today).
        note: Free-text note.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Cash credited and new balance, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        if kind == "interest":
            if tax_withheld or reinvest or reinvest_price:
                return {"status": "error", "error": "interest does not take tax_withheld / reinvest (book withholding tax with record_fee kind='tax')"}
            return _pm().record_interest(amount, currency, symbol=symbol, trade_date=trade_date, note=note,
                                         source="mcp", idempotency_key=idempotency_key)
        if not symbol:
            return {"status": "error", "error": "symbol is required for a dividend"}
        return _pm().record_dividend(symbol, amount, currency, tax_withheld=tax_withheld, reinvest=reinvest,
                                     trade_date=trade_date, note=note, reinvest_price=reinvest_price,
                                     source="mcp", idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def record_fee(
    amount: Annotated[float, Field(description="Amount paid (positive number); must be > 0.", gt=0)],
    currency: Annotated[str, Field(description="Currency the cash left in, e.g. 'CNY', 'USD', 'AUD'.")],
    kind: Annotated[Literal["fee", "tax"], Field(description="'fee' (default: account / remittance / standalone commission) or 'tax' (e.g. dividend tax settled afterwards).")] = "fee",
    symbol: Annotated[Optional[str], Field(description="Ticker the fee/tax relates to (optional; omit for account-level).")] = None,
    trade_date: Annotated[Optional[str], _DATE_FIELD] = None,
    note: Annotated[Optional[str], Field(description="Free-text note stored with the ledger row.")] = None,
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a fee or a tax the user already paid: debits ledger cash, positions
    unchanged. It is an account cost (inside NAV), not a withdrawal. Trade
    commissions need no separate entry — buy / sell already book the trade.
    Fails if the currency's cash balance is lower than the amount.

    Confirm the amount and date with the user before calling; this moves
    ledger cash.

    Args:
        amount: Amount paid; must be > 0.
        currency: Currency of the cash debited.
        kind: "fee" (default) or "tax".
        symbol: Related ticker (optional).
        trade_date: YYYY-MM-DD it was charged (default today).
        note: Free-text note.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        Cash debited and new balance, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().record_fee(amount, currency, symbol=symbol, kind=kind, trade_date=trade_date, note=note,
                                source="mcp", idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def record_split(
    symbol: Annotated[str, Field(description="yfinance ticker that split (must be held now or appear in the ledger).")],
    ratio: Annotated[float, Field(description="New shares per old share: a 10-for-1 split is 10, a 1-for-10 reverse split is 0.1. Must be > 0 and not 1.", gt=0)],
    trade_date: Annotated[Optional[str], Field(description="Ex-date of the split, YYYY-MM-DD (default: today). Pass the real ex-date when back-filling: account performance uses it to restate earlier trades.")] = None,
    note: Annotated[Optional[str], Field(description="Free-text note stored with the ledger row.")] = None,
    ledger_only: Annotated[bool, Field(description="Only write the ledger row, leave the holding's units / average cost untouched. Use it when the snapshot already reflects the split (e.g. you fixed the units by hand, or later trades were booked in post-split units).")] = False,
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a stock split / reverse split: units x ratio, average cost / ratio,
    cash unchanged (market value is unchanged). Call it once per split — a
    second call multiplies the position again; use an idempotency_key if
    unsure whether an earlier attempt landed. Rejected when the ledger already
    has trades / corrections for the symbol on or after trade_date (their units
    are already post-split, so multiplying the whole snapshot would invent
    shares) — pass ledger_only=true if the snapshot is already correct.

    Confirm symbol, ratio, and ex-date with the user before calling; this
    rewrites the position's units and average cost.

    Args:
        symbol: Ticker that split.
        ratio: New / old shares (10-for-1 = 10; 1-for-10 reverse = 0.1).
        trade_date: Ex-date YYYY-MM-DD (default today).
        note: Free-text note.
        ledger_only: Write the ledger row only; do not change units / average cost.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        New units / average cost (plus a `follow_up` hint), or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().record_split(symbol, ratio, trade_date=trade_date, note=note, ledger_only=ledger_only,
                                  source="mcp", idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def record_return_of_capital(
    symbol: Annotated[str, Field(description="yfinance ticker of an existing holding.")],
    amount: Annotated[float, Field(description="Cash received as return of capital; must be > 0.", gt=0)],
    currency: Annotated[str, Field(description="Currency received; must equal the holding's cost currency.")],
    trade_date: Annotated[Optional[str], _DATE_FIELD] = None,
    note: Annotated[Optional[str], Field(description="Free-text note stored with the ledger row.")] = None,
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record a return of capital (some ETF / REIT distributions): credits ledger
    cash, lowers the holding's average cost by amount / units (a cost
    reduction, not income), units unchanged. Cost floors at 0; any excess is
    reported as excess_over_cost (treat as a capital gain).

    Confirm symbol, amount, and date with the user before calling; this moves
    ledger cash and changes average cost.

    Args:
        symbol: Held ticker.
        amount: Cash received; must be > 0.
        currency: Currency of the cash (must match the holding's cost currency).
        trade_date: YYYY-MM-DD received (default today).
        note: Free-text note.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        New average cost, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().record_return_of_capital(symbol, amount, currency, trade_date=trade_date, note=note,
                                              source="mcp", idempotency_key=idempotency_key)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


# ---------- 场外基金两段式（ADR-027 PR3；写逻辑在 PortfolioManager.place/confirm/cancel_fund_order）----------
# 下单扣现金记在途（总资产按面值含它，不会中间假跌）→ 定价日净值公布后按净值换成份额（fund_confirm job 自动做，也可手动）。

@_tool(annotations=_MONEY)
def place_fund_order(
    symbol: Annotated[str, Field(description="Off-exchange China mutual fund: 'FUND:<6-digit code>' (a bare 6-digit code is also accepted).")],
    amount: Annotated[float, Field(description="Subscription amount in CNY (cash deducted now); must be > 0.", gt=0)],
    currency: Annotated[str, Field(description="Currency of the amount; off-exchange funds are CNY.")] = "CNY",
    order_ts: Annotated[Optional[str], Field(description=(
        "When the order was placed, ISO 8601 in Beijing time (e.g. '2026-10-19T14:30:00'); default now. "
        "Before 15:00 on a trading day the order is priced at that day's NAV, otherwise at the next trading day's. "
        "Pass the real time when back-filling an order placed earlier."))] = None,
    note: Annotated[Optional[str], Field(description="Free-text note stored with the order and ledger row.")] = None,
    idempotency_key: Annotated[Optional[str], _IDEM_FIELD] = None,
) -> Dict[str, Any]:
    """Record the first leg of an off-exchange fund purchase the user already
    placed with the fund platform: cash - amount, and the order is tracked as
    in transit (`status.pending_fund_orders`). Total assets do not change
    (the in-transit amount counts at face value), so there is no fake dip
    between order day and confirmation. Shares arrive when the pricing-day NAV
    is published: the `fund_confirm` job confirms automatically, or call
    `confirm_fund_order`. Bookkeeping only — openInvest never places orders.

    The expected confirm date uses a Monday-Friday calendar (no China holiday
    table) and a lag by fund type (QDII / FOF are slower, read from the fund's
    profile); the result says so (`calendar`, `lag_source`).

    Confirm fund, amount, and order time with the user before calling; this
    moves ledger cash.

    Args:
        symbol: FUND:<6 digits>.
        amount: Subscription amount in CNY; must be > 0.
        currency: Currency of the amount (CNY).
        order_ts: Order time, ISO 8601 Beijing time (default now).
        note: Free-text note.
        idempotency_key: Reuse the same key when retrying this exact call; recorded once.

    Returns:
        order_id, pricing day (`nav_date`), expected confirm date, and new cash
        balance, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().place_fund_order(symbol, amount, currency, order_ts=order_ts, note=note,
                                      idempotency_key=idempotency_key, source="mcp")
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def confirm_fund_order(
    order_id: Annotated[str, Field(description="order_id from place_fund_order / status.pending_fund_orders.")],
    nav: Annotated[Optional[float], Field(description=(
        "Unit NAV to confirm at. Omit to fetch the pricing day's published NAV (if it isn't published yet "
        "the call returns status 'pending_nav' and changes nothing)."), gt=0)] = None,
    fee: Annotated[Optional[float], Field(description="Actual subscription fee. Omit when unknown; use explicit 0 only for a known zero fee. Without both reported NAV and fee this creates only a tracking projection.", ge=0)] = None,
) -> Dict[str, Any]:
    """Second leg of an off-exchange fund purchase: turn an in-transit order
    into shares at the pricing day's NAV (units = (amount - fee) / nav; average
    cost updates, cash unchanged). The `fund_confirm` job does this
    automatically every weekday evening, so call it manually only to supply a
    NAV / fee yourself or to confirm early.

    Safe to call twice: an order that is already confirmed returns
    {"status": "already_confirmed"} (a cancelled one {"status": "cancelled"})
    and nothing changes. If the pricing-day NAV is not published yet the result
    is {"status": "pending_nav"} and the order stays in transit.

    Args:
        order_id: The order to confirm.
        nav: Unit NAV; omit to use the published NAV of the pricing day.
        fee: Subscription fee in CNY (default 0).

    Returns:
        Units added, NAV used and new average cost, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().confirm_fund_order(order_id, nav=nav, fee=fee, source="mcp")
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_MONEY)
def cancel_fund_order(
    order_id: Annotated[str, Field(description="order_id of an in-transit order (status 'placed').")],
) -> Dict[str, Any]:
    """Cancel an in-transit off-exchange fund order that was never executed
    (the user withdrew it on the fund platform): the amount returns to ledger
    cash. Only orders still in transit can be cancelled — a confirmed order
    already holds shares (use `sell` to book a redemption).

    Confirm with the user before calling; this moves ledger cash.

    Args:
        order_id: The in-transit order to cancel.

    Returns:
        Cash returned and new balance, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    try:
        return _pm().cancel_fund_order(order_id, source="mcp")
    except ValueError as e:
        return {"status": "error", "error": str(e)}


# ---------- strategy 写操作（issue #179：读写对等；实现共用 services.strategy_write）----------

_STRAT_W = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)


@_tool(annotations=_STRAT_W)
def confirm_position_limits(
    symbol: str, held_units: float, sellable_units: float, lot_size: int, currency: str,
    kind: Literal["equity", "etf"], observed_at: datetime,
) -> Dict[str, Any]:
    """Confirm the held and sellable shares, shares per lot, currency and timestamp
    actually shown by the broker. The quantity must match this ledger. Explicit zero
    can confirm a tracked stock or ETF has no position. Cash and fills are untouched.
    """
    _check_advisory()
    return _pm().confirm_position_limits(symbol, held_units=held_units, sellable_units=sellable_units,
                                         lot_size=lot_size, currency=currency, kind=kind, observed_at=observed_at)


@_tool(annotations=_STRAT_W)
def set_allocations(
    target_allocation_stock: Annotated[Optional[float], Field(description="Stock weight in [0, 1], e.g. 0.7. Pass together with target_allocation_cash (they must sum to ~1.0); omit both to leave the stock/cash split unchanged.", ge=0, le=1)] = None,
    target_allocation_cash: Annotated[Optional[float], Field(description="Cash weight in [0, 1], e.g. 0.3. Pass together with target_allocation_stock; omit both to leave the split unchanged.", ge=0, le=1)] = None,
    target_pcts: Annotated[Optional[Dict[str, Optional[float]]], Field(description="Per-asset target weights as {symbol: fraction of total assets in [0, 1]}, e.g. {'510300.SS': 0.3, 'GC=F': 0.2}. Symbols must already be tracked (see track_asset). A null value clears that asset's target (back to an equal split). The weights must sum to <= target_allocation_stock (the new one if you pass it in the same call).")] = None,
    alerts: Annotated[Optional[Dict[str, Optional[Dict[str, Optional[float]]]]], Field(description="Per-asset alert lines as {symbol: {rule: value}}, rule in price_above / price_below / day_drop_pct / day_rise_pct / drawdown_from_cost_pct, e.g. {'GC=F': {'price_below': 900, 'day_drop_pct': 2}}. Rules you name overwrite, a null rule value clears just that rule, rules you don't mention stay; a null for the whole symbol clears all its alerts. Symbols must already be tracked. *_pct values are percentage points (3 = 3%), unlike target_pct. Alerts are only delivered when INVEST_EVENT_ALERT=1 is set on the server.")] = None,
    action_plan_policy: Annotated[Optional[ActionPlanPolicy], Field(description="Replace the action plan limits and confirmed all-in proportional fee schedule. Use the user's stated constraints and exact tickers.")] = None,
) -> Dict[str, Any]:
    """Update the strategy's target allocation: the stock/cash ratio and/or
    the per-asset target weights that `rebalance_plan` reads, and/or the
    per-asset alert lines the price sentinel watches. The stock and
    cash values must sum to ≈1.0, and the per-asset weights must sum to at
    most the stock target; schema validation rejects and rolls back any write
    that would corrupt the strategy file. Everything in one call is validated
    and written atomically — to lower the stock target below the current sum
    of per-asset weights, pass the new weights in the same call.

    Use when the user says e.g. "set my target to 70% stock / 30% cash" or
    "put 30% in 510300.SS and 20% in gold".

    Args:
        target_allocation_stock: Stock weight in [0, 1], e.g. 0.7 (with cash).
        target_allocation_cash: Cash weight in [0, 1], e.g. 0.3 (with stock).
        target_pcts: {symbol: weight in [0, 1]} per tracked asset; null clears.
        alerts: {symbol: {rule: value}} alert lines per tracked asset; null
            clears a rule (or, for a whole symbol, all its rules).

    Returns:
        The updated allocation and target assets, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    from openinvest.services import strategy_write as svc
    try:
        return svc.set_allocations(target_allocation_stock, target_allocation_cash,
                                   target_pcts=target_pcts, alerts=alerts, action_plan_policy=action_plan_policy)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=_STRAT_W)
def track_asset(
    symbol: Annotated[str, Field(description="yfinance ticker to track, e.g. 'AAPL', '0700.HK', 'BTC-USD'.")],
    max_single_invest_cny: Annotated[Optional[float], Field(description="Per-decision investment cap in CNY. On a new entry, defaults to the strategy-level max_single_invest_cny; optional on update.")] = None,
    display_name: Annotated[Optional[str], Field(description="Human-friendly name shown in reports.")] = None,
    channel: Annotated[Optional[str], Field(description="Where the user actually buys it (broker/app name).")] = None,
    price_offset_pct: Annotated[Optional[float], Field(description="Systematic offset between quote and actual fill price, in percent (e.g. bank gold spread).")] = None,
    sell_fee_pct: Annotated[Optional[float], Field(description="Sell-side fee in percent, used by fee-aware math.")] = None,
    target_pct: Annotated[Optional[float], Field(description="Target weight of this asset as a fraction of total assets, in [0, 1] (0.3 = 30%); read by rebalance_plan. The weights of all tracked assets must sum to <= target_allocation_stock, otherwise the write is rejected and the current sum is reported. Assets without one split the remainder equally. To clear a target use set_allocations with a null value.", ge=0, le=1)] = None,
    alert_price_above: Annotated[Optional[float], Field(description="Alert when the price reaches or exceeds this level. Same price basis as status.current_price (held: cost currency, gold booking = CNY per gram; tracked-only: the quote source's own price).", gt=0)] = None,
    alert_price_below: Annotated[Optional[float], Field(description="Alert when the price falls to or below this level (same price basis as alert_price_above). Must be below alert_price_above if both are set.", gt=0)] = None,
    alert_day_drop_pct: Annotated[Optional[float], Field(description="Alert when the latest daily bar's drop vs the previous close reaches this many percentage points (3 = 3%, not a 0-1 fraction). On a closed market that is the last session; each trading day is reported once.", gt=0, le=100)] = None,
    alert_day_rise_pct: Annotated[Optional[float], Field(description="Alert when the latest daily bar's rise vs the previous close reaches this many percentage points (3 = 3%); each trading day is reported once.", gt=0)] = None,
    alert_drawdown_from_cost_pct: Annotated[Optional[float], Field(description="Alert when a held position is this many percentage points below its average cost (10 = 10%). Only evaluated for assets you hold.", gt=0, le=100)] = None,
) -> Dict[str, Any]:
    """Add a symbol to the tracked-asset list, or update an existing entry
    (idempotent upsert: only the fields you pass are changed). The tracked
    list decides which symbols the committee and DCA jobs cover. The
    alert_* parameters set per-asset alert lines the price sentinel checks
    every few minutes (price lines: 24h cooldown; day-move lines: once per trading day); each one you pass overwrites
    that line only. To clear a line use set_allocations with a null value.
    Delivery needs INVEST_EVENT_ALERT=1 on the server (default off — without
    it a hit is only logged to the event store, nothing is sent).

    Use when the user says "track AAPL", wants to change a tracked
    asset's cap/channel/fees/target weight, or says "alert me when X drops
    below N" / "tell me if it falls 3% in a day".

    Args:
        symbol: yfinance ticker to track (e.g. "AAPL", "0700.HK", "BTC-USD").
        max_single_invest_cny: Per-decision investment cap in CNY. On a new
            entry it defaults to the strategy-level max_single_invest_cny;
            optional on update.
        display_name: Human-friendly name shown in reports.
        channel: Where the user actually buys it (broker/app name).
        price_offset_pct: Systematic offset between the quote and the user's
            actual fill price, in percent (e.g. bank gold spread).
        sell_fee_pct: Sell-side fee in percent, used by fee-aware math.
        target_pct: Target weight as a fraction of total assets in [0, 1]
            (read by rebalance_plan); all tracked assets' weights must sum
            to <= target_allocation_stock or the write is rejected.
        alert_price_above / alert_price_below: price lines (status.current_price
            basis). alert_day_drop_pct / alert_day_rise_pct: the latest daily bar's move vs the
            previous close, percentage points. alert_drawdown_from_cost_pct:
            held position below average cost, percentage points.

    Returns:
        The stored asset entry, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    from openinvest.services import strategy_write as svc
    alerts = {k: v for k, v in {
        "price_above": alert_price_above,
        "price_below": alert_price_below,
        "day_drop_pct": alert_day_drop_pct,
        "day_rise_pct": alert_day_rise_pct,
        "drawdown_from_cost_pct": alert_drawdown_from_cost_pct,
    }.items() if v is not None}
    try:
        return svc.upsert_target_asset(symbol, {
            "max_single_invest_cny": max_single_invest_cny,
            "display_name": display_name,
            "channel": channel,
            "price_offset_pct": price_offset_pct,
            "sell_fee_pct": sell_fee_pct,
            "target_pct": target_pct,
            "alerts": alerts or None,
        })
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True))
def untrack_asset(
    symbol: Annotated[str, Field(description="yfinance ticker currently in the tracked list.")],
) -> Dict[str, Any]:
    """Remove a symbol from committee coverage. The tracked-asset list can be empty.

    DCA uses ``auto_dca_symbols``. To stop DCA for the symbol, also remove it
    from that list if configured there. This tool preserves holdings and trade
    history.

    Args:
        symbol: yfinance ticker currently in the tracked list.

    Returns:
        The updated tracked list, or {"status": "error", "error": ...}.
    """
    _check_advisory()
    from openinvest.services import strategy_write as svc
    try:
        return svc.remove_target_asset(symbol)
    except ValueError as e:
        return {"status": "error", "error": str(e)}


@_tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True))
def quality_status() -> Dict[str, Any]:
    """Read independent decision-quality alerts and evidence/learning eligibility.

    Check this before treating all-HOLD output as quiet success. Alerts are review
    requests, not permission to trade. Does not modify accounts or send messages.
    """
    _check_advisory()
    from openinvest.services.integrity_status import status as integrity_status
    return integrity_status()


# ---------- 委员会（Direct 路径） ----------

# structured_output=False：只回一份 JSON 文本。默认会再附一份 structuredContent（中文转义后体积翻倍），
# 宿主 Agent 的上下文里同一份出题内容出现两遍——实测 2.8 万字符的出题变成 5.5 万（2026-10-19）
@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
       structured_output=False)
def prepare_committee(
    symbol: Annotated[str, Field(description="A symbol already in strategy target_assets, e.g. 'GC=F', 'NDQ.AX'.")],
    provider: Annotated[str, Field(description="Actual reasoning host, needed to scope learned evidence.")] = "agent",
    model: Annotated[str, Field(description="Actual model or fixed role-model composition; unknown disables model-specific prior insights.")] = "",
    research_bundle_ref: _ResearchRef = None,
) -> Dict[str, Any]:
    """Step 1 of the agent-run committee (Coordinator path): get everything YOU
    need to play the 4 roles yourself — no backend LLM key involved.

    Returns the deterministic data blocks (regime, sentiment / defense flag,
    valuation, macro, events, portfolio, path reference) plus the 6 role
    prompts and `instructions` describing the 3 rounds. Run Macro / Quant /
    Risk (cheap subagents are fine), write the CIO memo yourself, then call
    `submit_committee` with the full transcript.

    The backend keeps its own copy of the deterministic facts from this call
    and uses them when you submit (defense downgrade, regime, path snapshot),
    so a fact you forget to paste cannot silently switch a rule off. Submit
    within 6 hours of preparing.
    """
    _check_advisory()
    from mcp.server.fastmcp.exceptions import ToolError
    from openinvest.core.committee_runner import prepare_committee_brief
    out = prepare_committee_brief(symbol, provider=provider if model else "agent", model=model,
                                  research_bundle_ref=research_bundle_ref)
    if out.get("status") == "error":
        raise ToolError(f"{out.get('error')} {out.get('hint', '')}".strip())
    return json.loads(json.dumps(out, ensure_ascii=False, default=str))


# 同 context_id 和同一正文的重试返回收据，不再重复记干预或消耗建议配额。
@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
def submit_committee(
    symbol: Annotated[str, Field(description="Same symbol you passed to prepare_committee.")],
    transcript: Annotated[str, Field(description="All sections, each starting with its separator line: === MACRO ===, === QUANT_R1 ===, === RISK_R1 ===, === QUANT_R2 ===, === RISK_R2 ===, === CIO ===.")],
    provider: Annotated[str, Field(description="Which agent played the roles, e.g. 'hermes', 'claude', 'codex'.")] = "agent",
    model: Annotated[str, Field(description="Model that actually played the roles, e.g. 'claude-sonnet-5-5'; omitted -> recorded as 'unknown'. The scorecard buckets verdicts by provider:model.")] = "",
    context_id: Annotated[str, Field(description="Exact context_id returned by prepare_committee; required to bind inputs and rules to this submission.")] = "",
    reasoning_review_json: Annotated[str,Field(description="Independent review JSON for the exact verification_request returned by an earlier submission; submit the unchanged original transcript. Omit for the first submission.")] = "",
) -> Dict[str, Any]:
    """Step 2 of the agent-run committee: hand in the transcript you produced
    from `prepare_committee`. The backend parses the CIO memo, applies the same
    deterministic rules as the backend-run committee (single-investment cap,
    defense downgrade, sanity checks), saves the decision and returns it.

    If the CIO section has no parseable verdict, nothing is saved and this
    returns an error — fix the CIO section and submit again.

    Returns:
        `decision_id`, the post-rule `verdict` object, `saved` path and
        `facts_source` ("prepare" = rules used the facts saved at prepare time;
        "transcript" = no recent prepare found, facts were read from your text).
    """
    _check_advisory()
    from mcp.server.fastmcp.exceptions import ToolError
    from openinvest.core.committee_runner import save_committee_transcript
    from openinvest.core.decision_ledger import llm_failure_reason, parse_committee_file
    if not transcript.strip():
        raise ToolError("transcript is empty")
    try:
        res = save_committee_transcript(symbol, transcript, provider=provider, model=model, context_id=context_id,reasoning_review_json=reasoning_review_json or None)
    except ValueError as e:
        raise ToolError(str(e)) from e
    if res.get("status")=="verification_required":return res
    from pathlib import Path
    parsed = parse_committee_file(Path(res["saved"])) or {}
    reason = llm_failure_reason(parsed)
    from openinvest.core.holder_direction import public_verdict
    return {
        "decision_id": res["decision_id"],
        "verdict": json.loads(json.dumps(public_verdict(res["verdict"],current=res.get('current_direction_valid',True)), default=str)),
        "saved": res["saved"],
        "evidence_id": res["decision_id"],
        "context_id": res["context_id"],
        "replayed": res.get("replayed", False),
        "response_type": res.get("response_type", "new_decision"),
        "current_advice_valid": res.get("current_advice_valid", False),
        "facts_source": (parsed.get("input_health") or {}).get("facts_source"),
        **({"degraded": reason} if reason else {}),
    }


_COMMITTEE_LOCK = asyncio.Lock()

@_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
async def run_committee(
    symbol: Annotated[str, Field(description=(
        "Symbol to analyze. Listed assets use yfinance tickers: US 'AAPL', A-share '603083.SS' (Shanghai) / "
        "'000001.SZ' (Shenzhen), HK '0700.HK', exchange ETF '510300.SS', crypto 'BTC-USD', futures 'GC=F'. "
        "China off-exchange (OTC) mutual funds use 'FUND:<6-digit code>', e.g. 'FUND:110011'. "
        "A bare 6-digit code is rejected — add the suffix or the FUND: prefix."))],
    force: Annotated[bool, Field(description="Re-run even if a verdict already exists for today.")] = False,
    max_rounds: Annotated[int, Field(description="Cross-challenge debate rounds.", ge=1)] = 1,
    ctx: Optional[Context] = None,
    research_bundle_ref: _ResearchRef = None,
) -> Dict[str, Any]:
    """Run the 4-role LLM investment committee on a symbol (Direct path):
    Macro Strategist, Quant Analyst, and Risk Officer debate from isolated
    evidence, then a CIO synthesizes one calibrated BUY/HOLD/SELL-style
    verdict with a written memo.

    Requires a backend LLM key (e.g. DEEPSEEK_API_KEY) and takes 30-90s on
    a cache miss. If the symbol was already analyzed today, the cached
    verdict is returned instantly unless `force` is set. Sends MCP progress
    notifications per debate phase when the client asks for them. Decision
    support only — the human always executes.

    Args:
        symbol: Symbol to analyze. Listed assets use yfinance tickers: US
            "AAPL", A-share "603083.SS" (Shanghai) / "000001.SZ" (Shenzhen),
            HK "0700.HK", exchange ETF "510300.SS", crypto "BTC-USD", futures
            "GC=F". China off-exchange (OTC) mutual funds use
            "FUND:<6-digit code>", e.g. "FUND:110011". A bare 6-digit code is
            rejected — add the suffix or the FUND: prefix.
        force: Re-run even if a verdict already exists for today.
        max_rounds: Cross-challenge debate rounds (default 1).

    Returns:
        Object with `decision_id`, `cached` flag, `verdict` and
        `confidence_lookup` (show this to the user instead of the
        self-reported confidence). The shape differs by path:
        - `cached: false` (fresh run): `verdict` is an object (verdict,
          confidence, suggested allocation, ...).
        - `cached: true` (today's transcript): `verdict` is the verdict string,
          with `confidence`, `alloc_cny`, `alloc_currency` alongside, plus the
          CIO memo as `cio_memo` and the deterministic `input_health` block
          (empty inputs, rewrite rules applied, forced HOLD) — no need to call
          `explain_decision` just to read them.
    """
    import json
    from mcp.server.fastmcp.exceptions import ToolError
    from openinvest.core.decision_ledger import (
        is_unclear, llm_failure_reason, parse_committee_file, parse_committee_text, research_receipt,
    )
    from openinvest.core.memory_store import MemoryStore
    from openinvest.jobs.review_calc import confidence_display
    from openinvest.jobs.verdict_review import load_confidence_lookup
    from datetime import datetime

    advisory = is_advisory_mode()
    try:
        require_research_account(research_bundle_ref)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if not force and not advisory:
        today = datetime.now().strftime("%Y-%m-%d")
        safe = safe_symbol(symbol)
        cached = MemoryStore().root / ".committee" / today / f"{safe}.md"
        cached_text = cached.read_text(encoding="utf-8") if cached.exists() else None
        parsed = parse_committee_text(cached_text) if cached_text is not None else None
        # CIO 没出裁决（UNCLEAR）的记录不当缓存，直接重跑；部分角色失败的照常命中但带 degraded
        # （单个角色持续失败时不至于每次调用都重跑整轮委员会）
        from openinvest.core.decision_evidence import current_decision
        from openinvest.utils.llm import get_llm_config_safe
        if parsed and not is_unclear(parsed) and current_decision(
            MemoryStore().root, parsed.get("input_health", {}), symbol, verdict=parsed,
            expected_model=get_llm_config_safe()[2], transcript=cached_text,
            expected_research_bundle_ref=research_bundle_ref,
        ):
            return {"cached": True, "decision_id": parsed["input_health"]["decision_id"],
                    "context_id": parsed["input_health"]["context_id"],
                    **{k: parsed[k] for k in ("verdict", "confidence", "alloc_cny", "alloc_currency")},
                    "confidence_lookup": confidence_display(parsed, load_confidence_lookup(),
                                                            with_raw=False),
                    # 与 CLI 同款：缓存命中也带 memo 与 Input Health，agent 不必再 explain_decision
                    "cio_memo": parsed["cio_memo"], "input_health": parsed["input_health"],
                    **research_receipt(parsed["input_health"]),
                    **({"degraded": llm_failure_reason(parsed)} if llm_failure_reason(parsed) else {})}

    from openinvest.core.committee_runner import run_committee_session

    step = 0

    async def _report_phase(progress: int, message: str) -> None:
        if ctx is None:
            return
        meta = ctx.request_context.meta
        if meta is None or meta.progressToken is None:
            return
        # FastMCP Context.report_progress in SDK 1.28 omits related_request_id.
        # Without it HTTP routes notifications to the standalone GET stream,
        # which stateless sessions do not share with the tools/call POST.
        await ctx.session.send_progress_notification(
            progress_token=meta.progressToken, progress=progress, message=message,
            related_request_id=ctx.request_id,
        )

    def _on_phase(ev: Dict[str, Any]) -> None:
        # 委员会在 worker 线程里回调；进度通知回事件循环发。client 没给 progressToken
        # 时不发送；HTTP 使用当前请求的 SSE 流传递进度。
        nonlocal step
        if ctx is None:
            return
        step += 1
        try:
            anyio.from_thread.run(_report_phase, step, str(ev.get("phase", "")))
        except Exception:  # noqa: BLE001  进度只是提示，发不出去不影响委员会
            pass

    # issue #133 差距 #2：30-90s 的委员会放 worker 线程，事件循环照常响应同实例其他调用。
    # ponytail: 进程内全局锁保持原来"同一时刻只跑一个委员会"的语义（sync 工具时代是
    # 隐式串行，去掉它会暴露并发写，同 #233-3）；要并行再换成按 symbol 分锁
    async with _COMMITTEE_LOCK:
        out = await anyio.to_thread.run_sync(lambda: run_committee_session(
            symbols=[symbol], max_debate_rounds=max_rounds, progress_callback=_on_phase,
            research_bundle_ref=research_bundle_ref))
    res = (out.get("asset_committees") or {}).get(symbol) or {}
    from openinvest.core.holder_direction import current_public_verdict
    v = res.get("verdict") if isinstance(res, dict) else None
    if not isinstance(v, dict):
        raise ToolError(res.get("error") or "Committee returned no verdict")
    failure = llm_failure_reason({"verdict": v["verdict"], "input_health": res.get("input_health")})
    if failure and v["verdict"] == "UNCLEAR":
        # 没有裁决可给：报错而不是返回一个 UNCLEAR"结果"（2026-10-09 Codex 实测 402 时 isError=false）
        raise ToolError(f"委员会没跑成：{failure}。多半是后端 LLM 调用失败（key / 额度 / 参数），"
                        f"先跑 doctor；失败记录已存档但不会当缓存，修好后直接重跑。")
    if not advisory and not (v.get("decision_id") and v.get("context_id")):
        raise ToolError("Committee verdict lacks its persisted decision_id or context_id")
    return {
        "cached": False,
        "decision_id": v.get("decision_id"),
        "context_id": v.get("context_id"),
        **research_receipt(res.get("input_health", {})),
        "verdict": json.loads(json.dumps(current_public_verdict(MemoryStore().root, symbol, v) if isinstance(v,dict) else res, default=str)),
        "confidence_lookup": (confidence_display(v, load_confidence_lookup(), with_raw=False)
                              if isinstance(v, dict) else None),
        # 有角色没产出但 CIO 仍给了（被强制的）HOLD：照给，但必须让 agent 看见并转告用户
        **({"degraded": failure} if failure else {}),
    }


# ---------- streamable-HTTP transport（remote MCP，issue #179 后续：REST 退役路线 A）----------


@mcp.custom_route("/health", methods=["GET"])
async def _health(_request):  # noqa: ANN001
    """探活（鉴权豁免，对齐 web_api /api/health）。custom route 只在
    streamable_http_app() 物化——stdio 模式不起 HTTP 栈，注册零影响。"""
    from starlette.responses import JSONResponse

    return JSONResponse({"status": "ok"})


class _BearerAuthMiddleware:
    """与 web_api._bearer_token_auth 同语义（同一 INVEST_API_TOKEN，两处注释互指对齐）：

    - 不设 token → 直通（仅限 loopback 开发形态；_serve_http 拒绝"非 loopback 且无 token"）
    - 设了 token → 除 /health 外所有 HTTP 请求必须 `Authorization: Bearer <token>`
    - 每请求读 env（systemd reload / 测试 monkeypatch 即时生效）
    - secrets.compare_digest 防时序侧信道；token 永不进日志、永不进响应体

    原生 ASGI 三段式（不用 BaseHTTPMiddleware：它对流式响应有历史坑，且这里
    只需改写 4xx 短路径）。lifespan / websocket scope 原样穿透。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        import os
        import secrets as _secrets

        if scope["type"] != "http" or scope.get("path") == "/health":
            await self.app(scope, receive, send)
            return
        token = os.getenv("INVEST_API_TOKEN", "").strip()
        if token:
            # 取第一个 authorization 头（对齐 Starlette Headers.get / web_api 语义；
            # dict() 会取最后一个，重复头时两面行为漂移）
            auth = next(
                (v for k, v in (scope.get("headers") or []) if k == b"authorization"),
                b"",
            ).decode("latin-1")
            provided = auth[7:].strip() if auth.startswith("Bearer ") else ""
            if not (provided and _secrets.compare_digest(provided, token)):
                import json as _json

                body = _json.dumps({
                    "detail": (
                        "unauthorized：本 hub 开启了 INVEST_API_TOKEN 鉴权，"
                        "请求需带 `Authorization: Bearer <token>`"
                    )
                }, ensure_ascii=False).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def _configure_http_settings(host: str, port: int) -> None:
    """HTTP transport 的全部 settings 突变（_serve_http 与测试共用一套组装）。

    Host 校验（SDK DNS-rebinding 防护）三档，按**信任边界**排：
    1) INVEST_MCP_ALLOWED_HOSTS 显式白名单 → 开校验（最紧；条目支持 host:* 通配端口）
    2) 设了 INVEST_API_TOKEN → 关校验：DNS-rebinding 的威胁模型是"浏览器页面打
       无鉴权本机服务"，而浏览器发起的重绑请求带不上 Authorization 头（先吃
       _BearerAuthMiddleware 的 401）。文档推荐形态 = 绑 loopback + Caddy 反代，
       下游 Host 是公网域名——此档若开校验会把全部合法流量 421（review 真机踩过）
    3) 无 token（_serve_http 守卫保证此时必为 loopback 绑定）→ 显式恢复 SDK 的
       loopback 白名单——无鉴权本机服务正是 rebinding 防护该管的形态
    """
    import os

    from mcp.server.transport_security import TransportSecuritySettings

    mcp.settings.host = host
    mcp.settings.port = port
    mcp.settings.stateless_http = True
    # SSE sends headers immediately, progress notifications and SDK heartbeat
    # comments while slow tools run; JSON waits silently for the final result.
    mcp.settings.json_response = False

    token = os.getenv("INVEST_API_TOKEN", "").strip()
    allowed = os.getenv("INVEST_MCP_ALLOWED_HOSTS", "").strip()
    if allowed:
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[h.strip() for h in allowed.split(",") if h.strip()],
        )
    elif token:
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        )
    else:
        # Rebuild explicitly: previous token/allowlist settings must not leak
        # into an unauthenticated app when this singleton is reconfigured.
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )


def _serve_http() -> None:
    """streamable-HTTP 常驻服务（`openinvest-mcp --http`）。

    - 绑定：INVEST_MCP_HOST（默认 127.0.0.1，生产由 Caddy/CF 反代）/ INVEST_MCP_PORT（默认 8766）
    - 非 loopback 绑定且未设 INVEST_API_TOKEN → 拒绝启动（信任边界不裸奔）
    - stateless + SSE：22 个工具全无状态；请求内推送进度与心跳，避免慢工具在代理读超时前一直静默
    - /health 探活豁免鉴权（对齐 web_api 的 /api/health 语义）
    """
    import os
    import sys

    import uvicorn

    host = os.getenv("INVEST_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("INVEST_MCP_PORT", "8766"))
    token = os.getenv("INVEST_API_TOKEN", "").strip()
    if not token and host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit(
            f"拒绝启动：绑定 {host}（非 loopback）但 INVEST_API_TOKEN 未设置。"
            "远端暴露必须有 bearer 鉴权——在 .env 设 INVEST_API_TOKEN，"
            "或改绑 127.0.0.1 走反向代理。"
        )

    _configure_http_settings(host, port)

    app = mcp.streamable_http_app()
    app.add_middleware(_BearerAuthMiddleware)
    uvicorn.run(app, host=host, port=port)


EMBEDDED_CHECK_SECONDS = 300


def _start_embedded_scheduler() -> None:
    """stdio 模式兜底常驻：用户只装了插件、没装系统服务时，由本进程拉起一个调度器子进程。

    插件用户原本没有任何东西在跑 jobs/*.yml——新闻队列、价格哨兵、净值快照、备份永远是空的
    （2026-10-27 hermes-clone 实测）。宿主常驻（Hermes gateway）→ 调度器跟着常驻；宿主退出 →
    子进程跟着退（runner --embedded-parent）。用子进程不用线程：job 的 print / 子进程输出碰不到
    JSON-RPC 的 stdout，重活也不和工具调用抢 GIL。

    不起的情况：已有调度器持锁（系统服务 / 生产 daemon / 另一个 MCP 拉起的）；
    INVEST_EMBEDDED_SCHEDULER=0；顾问模式（群聊共享账本）；远端模式（INVEST_API_BASE，账本和调度器在 hub 上，
    本地残留的 memory/ 是过期副本）；还没 onboarding（没东西可盯）；非 POSIX（锁是 fcntl）。
    """
    import os
    import subprocess
    import sys
    import threading
    import time

    if (os.name != "posix" or is_advisory_mode() or os.getenv("INVEST_API_BASE", "").strip()
            or os.getenv("INVEST_EMBEDDED_SCHEDULER", "1").strip() == "0"):
        return

    def loop() -> None:
        from openinvest.core import memory_store
        from openinvest.scheduler.lock import holder

        child = None
        while True:
            try:
                if ((child is None or child.poll() is not None)
                        and (memory_store.MEMORY_ROOT / "user.md").exists()
                        and holder() is None):
                    child = subprocess.Popen(
                        [sys.executable, "-m", "openinvest.scheduler.runner",
                         "--embedded-parent", str(os.getpid())],
                        stdin=subprocess.DEVNULL, stdout=2,  # 子进程 stdout 也进 stderr，不碰 JSON-RPC
                    )
            except Exception as e:  # noqa: BLE001  兜底常驻失败不能拖垮 MCP 本身
                print(f"[embedded-scheduler] 启动失败（{EMBEDDED_CHECK_SECONDS}s 后重试）: {e}", file=sys.stderr)
            time.sleep(EMBEDDED_CHECK_SECONDS)

    threading.Thread(target=loop, name="embedded-scheduler", daemon=True).start()


def _apply_scope(scope: str) -> None:
    """INVEST_MCP_SCOPE：同一个 server 拆成两条宿主配置，按工具注解分（单一可信源，宿主配置里不写工具清单）。

    - ``agent``：除 destructiveHint 以外的全部工具（读 + 新闻队列 / 委员会出题收卷 / 日报 / 策略）
    - ``ledger``：只留 destructiveHint 的（动钱、删关注、删新闻源）

    为什么要拆（2026-10-27 hermes-clone 实测）：Hermes 的 ``trust: untrusted`` 按 server 生效、每次调用都要人点
    批准、没有"永久允许"——cron 里 pending_news / submit_committee 全被拦，交互里跑一次委员会要点好几次。
    agent 那条给 full trust，ledger 那条保持 untrusted，动钱前照样先问。不设 = 全部工具（Claude Code 等）。
    """
    if not scope:
        return
    if scope not in ("agent","ledger","automation"):raise ValueError("Unknown INVEST_MCP_SCOPE; refusing an unrestricted server")
    if scope=="automation":
        from openinvest.utils.llm import reasoning_by_agent
        if not reasoning_by_agent():raise ValueError("Automation scope requires INVEST_REASONING_BY=agent; implicit backend inference is unavailable")
    for t in asyncio.run(mcp.list_tools()):
        if scope=="automation":
            if t.name not in AUTOMATION_ALLOWED_TOOLS:mcp.remove_tool(t.name)
            continue
        destructive = bool(t.annotations and t.annotations.destructiveHint)
        if destructive != (scope == "ledger"):
            mcp.remove_tool(t.name)


def _claim_stdout_for_jsonrpc():
    """stdio 模式下 fd 1 只许走 JSON-RPC：复制一份真 stdout 留给 transport，再把 fd 1 指到 stderr。

    业务代码里散着 print（exchange_fee 的 "🔄 [yfinance] Refreshing ..." 等），C 扩展和继承 stdout 的
    子进程也会写 fd 1——这些字节进了 JSON-RPC 通道，宿主逐行解析：单独成行时报错丢弃，偶尔粘在真回包
    前面，整行连同回包一起被丢，调用干等到宿主超时（2026-10-27 Hermes 上 submit_committee /
    prepare_committee 各卡满 1200s）。在 fd 层改道一次兜住所有来源，不去逐个改 print。

    stdout 没有真 fd（被测试框架替换等）时返回 None，调用方退回 FastMCP 默认 transport。
    """
    import os
    import sys

    try:
        out_fd, err_fd = sys.stdout.fileno(), sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    sys.stdout.flush()
    proto = os.fdopen(os.dup(out_fd), "wb")
    os.dup2(err_fd, out_fd)
    return proto


async def _run_stdio(proto) -> None:
    """同 FastMCP.run_stdio_async，只是 transport 写 `_claim_stdout_for_jsonrpc` 留下的那份真 stdout。"""
    from io import TextIOWrapper

    import anyio
    from mcp.server.stdio import stdio_server

    out = anyio.wrap_file(TextIOWrapper(proto, encoding="utf-8"))
    async with stdio_server(stdout=out) as (read_stream, write_stream):
        await mcp._mcp_server.run(read_stream, write_stream, mcp._mcp_server.create_initialization_options())


DASHBOARD_APP_URI = "ui://openinvest/dashboard.html"


@mcp.resource(
    DASHBOARD_APP_URI,
    name="openInvest Dashboard",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def dashboard_html() -> str:
    """Return the static app shell without any account data."""
    from pathlib import Path

    return Path(__file__).with_name("dashboard_app.html").read_text(encoding="utf-8")


@_tool(
    annotations=_RO,
    title="openInvest Dashboard",
    meta={
        "ui": {"resourceUri": DASHBOARD_APP_URI},
        "com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "openInvest"},
                                                    {"type": "global", "title": "openInvest"}]},
    },
)
def open_dashboard(
    days: Annotated[int, Field(ge=1, le=3650, description="History lookback in calendar days.")] = 30,
) -> Any:
    """Show current positions, cash and up to 30 recent historical decisions and ledger entries."""
    _check_advisory()
    from mcp.types import CallToolResult, TextContent
    from openinvest.services.skill_views import build_dashboard_view

    payload = build_dashboard_view(days)
    summary = {
        "total_assets_cny": payload["total_assets_cny"],
        "holdings_count": len(payload["all_holdings"]),
        "decisions_count": len(payload["decisions"]),
        "history_count": len(payload["history"]),
        "notices": payload["notices"],
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(summary, ensure_ascii=False))],
        structuredContent=payload,
    )


def main() -> None:
    import argparse
    import os

    p = argparse.ArgumentParser(prog="openinvest-mcp")
    p.add_argument(
        "--http", action="store_true",
        help="streamable-HTTP transport（remote MCP，INVEST_MCP_HOST/PORT，默认 stdio）",
    )
    args=p.parse_args()
    scope=os.getenv("INVEST_MCP_SCOPE", "").strip().lower()
    _apply_scope(scope)
    if args.http:
        _serve_http()  # hub 上常驻的服务：调度器由 hub 自己的 daemon 管，不内嵌
    else:
        proto = _claim_stdout_for_jsonrpc()
        if scope not in ("ledger","automation"):
            _start_embedded_scheduler()
        if proto is None:
            mcp.run()  # stdio transport
        else:
            import anyio

            anyio.run(_run_stdio, proto)


if __name__ == "__main__":
    main()
