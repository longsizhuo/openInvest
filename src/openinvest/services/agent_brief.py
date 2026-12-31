"""给宿主 Agent 的一段离线账本摘要（`openinvest brief`）：插件钩子在会话开头 / 账本变化时注入。

为什么要有：Hermes 不把 MCP server 的 instructions 放进提示词，Agent 只有在用户说"持仓 / 投资"时
才想起 openInvest；问"英伟达最近怎么样，该继续拿吗"（NVDA 就在账本里）只会去网页搜索。给它一行
"账本里有什么、今天有什么待办"，同样的问题就会先查账本（2026-10-27 hermes-clone 对照实验）。

硬约束：
- 纯本地读、不联网——钩子可能每个会话都调，yfinance 一卡就拖住对话；
- 不调 agent_queue.pending_news() / pending_committees() 包装函数：它们会 mark_drained，
  看门狗就再也看不到"有待办但没人来取"；只用纯读的 *_items()；
- 顾问模式（群聊共享账本）不列持仓。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

from openinvest.calc.symbols import is_ticker
from openinvest.utils.advisory import is_advisory_mode
from openinvest.utils.read_only import ReadOnlyWalUnavailable

MAX_SYMBOLS = 15
MAX_RECENT_DECISIONS = 8
_VERDICTS = {"BUY", "ACCUMULATE", "HOLD", "TRIM", "SELL", "UNCLEAR"}
# 群聊里 "the user" 指谁说不清（Hermes 群会话也注入，#562 评审）——写成 Agent 的主人
HEADER = "[openInvest] This agent's owner keeps their investment ledger in openInvest (MCP server `openinvest`)."
ROUTING = ("For any question about stocks, funds, ETFs, gold, crypto, markets, macro, buying or selling, "
           "or the owner's money: call the openinvest tools first (status / live_prices / committee), "
           "then add web search if needed.")


def build_brief(root: Path, *, account_view: bool = False) -> Dict[str, Any]:
    from openinvest.core.decision_ledger import parse_committee_file
    from openinvest.core.portfolio_manager import MemoryNotInitialized, PortfolioManager
    from openinvest.services import agent_queue

    if is_advisory_mode():
        return {"status": "ok", "advisory": True}
    try:
        pm = PortfolioManager()
    except MemoryNotInitialized:
        return {"status": "needs_setup"}

    holdings = [{"symbol": h.get("symbol"), "name": h.get("display_name") or h.get("name")}
                for h in pm.holdings if h.get("symbol")]
    held = {h["symbol"] for h in holdings}
    watchlist = [a["symbol"] for a in (pm.strategy.get("target_assets") or [])
                 if a.get("symbol") and a["symbol"] not in held]

    pending: dict[str, int | None] = {}
    for name, load in (("news", agent_queue.pending_news_items), ("committees", agent_queue.pending_committee_items)):
        try:
            pending[name] = len(load())
        except ReadOnlyWalUnavailable:
            pending[name] = None
    brief = {
        "status": "ok",
        "holdings": holdings,
        "watchlist": watchlist,
        "pending": pending,
    }
    if account_view:
        return _account_view(pm, brief)

    from openinvest.scheduler.lock import holder
    from openinvest.scheduler.service_unit import unit_path

    verdicts: List[Dict[str, Any]] = []
    day_dir = pm.store.root / ".committee" / datetime.now().strftime("%Y-%m-%d")
    for md in sorted(day_dir.glob("*.md")) if day_dir.is_dir() else []:
        parsed = parse_committee_file(md)
        if parsed:
            verdicts.append({"symbol": parsed.get("symbol") or md.stem, "verdict": parsed["verdict"]})
    sched = holder(root)
    return {
        **brief, "verdicts_today": verdicts,
        # {} = 持有者刚抢到锁、还没写完正文：也算在跑
        "scheduler": (sched.get("mode") or "unknown") if sched is not None else None,
        "service_installed": unit_path().exists(),
    }


def _account_view(pm: Any, brief: Dict[str, Any]) -> Dict[str, Any]:
    from openinvest.core.decision_ledger import decision_transcripts
    from openinvest.services.discipline import discipline_summary

    holdings = [{"symbol": h["symbol"], "units": float(h.get("units") or 0),
                 "is_tracking_only": bool(h.get("is_tracking_only"))}
                for h in pm.holdings if is_ticker(h.get("symbol"))]
    watchlist = [symbol for symbol in brief["watchlist"] if is_ticker(symbol)]
    today = date.today()
    recent = decision_transcripts(pm.store.root, cutoff=(today - timedelta(days=30)).isoformat(),
                                  known_symbols=[*watchlist, *(h["symbol"] for h in holdings)])
    decisions = [{"date": row["date"], "symbol": row["symbol"], "verdict": row["parsed"]["verdict"]}
                 for row in recent if row["date"] <= today.isoformat() and is_ticker(row["symbol"])
                 and row["parsed"]["verdict"] in _VERDICTS]
    discipline = discipline_summary(include_outcomes=False)
    try:
        allocation = _allocation_snapshot(pm, today.isoformat())
    except ReadOnlyWalUnavailable:
        allocation = {"status": "unavailable", "reason": "market_wal_unavailable"}
    return {
        "status": brief["status"], "pending": brief["pending"],
        **({"pending_stale": True} if None in brief["pending"].values() else {}),
        "holdings": holdings[:MAX_SYMBOLS], "holdings_count": len(holdings),
        "watchlist": watchlist[:MAX_SYMBOLS], "watchlist_count": len(watchlist),
        "allocation": allocation,
        "discipline": {"verdict_count": discipline["inaction"]["total_verdicts"],
                       "hold_rate": discipline["inaction"]["hold_rate"],
                       "interventions": discipline["interventions"]["total"]},
        "recent_decisions": decisions[:MAX_RECENT_DECISIONS],
    }


def _allocation_snapshot(pm: Any, day: str) -> Dict[str, Any]:
    from openinvest.db.market_store import market_price_snapshot
    from openinvest.services.account_performance import GOLD_PROXY_KIND, _at, _fx_series, _price_series
    from openinvest.services.review_plan_conditions import _BANK_GOLD_SYMBOL
    from openinvest.utils.base_currency import base_currency
    from openinvest.utils.fx import total_portfolio_value, unvalued

    base = base_currency()
    if not re.fullmatch(r"[A-Z]{3,5}", base):
        return {"status": "unavailable", "reason": "invalid_base_currency"}
    cash = {key: value for key, value in pm.cash.items() if value}
    positions = [h for h in pm.holdings if not h.get("is_tracking_only") and float(h.get("units") or 0) > 0]
    pending = pm.pending_fund_orders()
    if not (cash or positions or pending):
        return {"status": "empty", "base_currency": base}
    if any(h["symbol"].upper() == _BANK_GOLD_SYMBOL for h in positions):
        return {"status": "unavailable", "reason": "native_bank_position_mark_unavailable"}
    if any(h.get("proxy_kind") == GOLD_PROXY_KIND and str(h.get("cost_currency") or "CNY").upper() != "CNY"
           for h in positions):
        return {"status": "unavailable", "reason": "inconsistent_gold_currency"}

    currencies = set(cash) | {str(row.get("cost_currency") or "CNY").upper() for row in positions}
    currencies.update(str(row.get("currency") or "CNY").upper() for row in pending)
    with market_price_snapshot() as store:
        rates = {currency: _at(_fx_series(store, currency, base), day)[0] for currency in currencies if currency != base}
        prices = {h["symbol"]: _at(_price_series(store, h["symbol"], h, since=day)[0], day)[0]
                  for h in positions}

    account = SimpleNamespace(cash=cash, holdings=positions, pending_fund_orders=lambda: pending)
    total, quality = total_portfolio_value(account, prices, base, rate_override=rates)
    out: Dict[str, Any] = {
        "base_currency": base, "as_of": day, "valuation_basis": "cached_closes_with_cost_fallback",
        "cost_fallback_count": sum(value == "cost_fallback" for value in quality.values()),
        "unvalued_count": len(unvalued(quality)),
    }
    if out["unvalued_count"] or total <= 0:
        return {**out, "status": "unavailable", "reason": "incomplete_valuation" if out["unvalued_count"]
                else "nonpositive_account_value"}

    cash_value, _ = total_portfolio_value(SimpleNamespace(cash=cash, holdings=[]), {}, base, rate_override=rates)
    current_cash = cash_value / total
    return {
        **out, "status": "ok", "total_value": total,
        "invested": _allocation_weight(1.0 - current_cash, pm.strategy.get("target_allocation_stock")),
        "cash": _allocation_weight(current_cash, pm.strategy.get("target_allocation_cash")),
    }


def _allocation_weight(current: float, target: Any) -> Dict[str, Any]:
    try:
        target = float(target)
    except (TypeError, ValueError):
        target = -1.0
    return {"current_pct": round(current * 100, 2),
            "target_pct": round(target * 100, 2) if 0 <= target <= 1 else None,
            "drift_pp": round((current - target) * 100, 2) if 0 <= target <= 1 else None}


def _symbols(items: List[str]) -> str:
    shown = ", ".join(items[:MAX_SYMBOLS])
    return shown + (f" (+{len(items) - MAX_SYMBOLS} more)" if len(items) > MAX_SYMBOLS else "")


def render_brief_text(b: Dict[str, Any]) -> str:
    """给钩子注入的一段话（英文给模型读；标的名保留原文）。"""
    if b.get("status") == "needs_setup":
        return ("[openInvest] Installed but not set up yet. When the user talks about investing, "
                "use the openinvest:invest-setup skill to onboard them.")
    lines = [HEADER]
    if not b.get("advisory"):
        if b.get("holdings"):
            lines.append("Holdings: " + _symbols(
                [f"{h['symbol']} ({h['name']})" if h.get("name") else h["symbol"] for h in b["holdings"]]) + ".")
        if b.get("watchlist"):
            lines.append("Watchlist: " + _symbols(b["watchlist"]) + ".")
        if b.get("verdicts_today"):
            lines.append("Today's committee verdicts: "
                         + ", ".join(f"{v['symbol']} {v['verdict']}" for v in b["verdicts_today"]) + ".")
        p = b.get("pending") or {}
        if p.get("news") or p.get("committees"):
            lines.append(f"Waiting for you: {p.get('news', 0)} news item(s) to judge, "
                         f"{p.get('committees', 0)} committee run(s) — see the openinvest:invest skill "
                         "(pending_news / pending_committees).")
        # 只靠内嵌调度器时不报：会话开头钩子多半跑在 MCP 进程（和它拉起的调度器）之前，报了是误报。
        # 装了系统服务却没人持锁才是真故障
        if b.get("service_installed") and not b.get("scheduler"):
            lines.append("The openInvest background service is installed but not running, so news and prices "
                         "are not being collected (run doctor for the fix).")
    lines.append(ROUTING)
    return " ".join(lines)


def render_fallback_text() -> str:
    """摘要读失败（账本解析出错 / events.db 被锁）时钩子仍拿到的最小提示：不列账本，只给路由规则。"""
    return f"{HEADER} {ROUTING}"
