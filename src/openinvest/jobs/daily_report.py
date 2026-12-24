"""每日投资报告 - Investment Committee 模式（4 角色）

替代旧的 main.py + bull/bear/judge/manager 多步骤管线。

流程：
1. Macro Strategist 跑 1 次（跨资产共享）
2. 对每个资产跑 Quant + Risk Officer + CIO（4 角色，但 Macro 是外部传入）
3. 直接拼报告发邮件 — 不再有 manager 综合层（CIO 已经综合）

LLM 调用次数: 1 (macro) + 3 * N (asset committee)
对比旧版: 1 (macro) + 5 * N (debate) + 1 (manager) → 新版省 token
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# 三路径统一架构（2026-05-16）：daily_report 不再直接 import core.committee 原语,
# 全部走 core.committee_runner 的 service layer (run_committee_session)
# 防漂移契约: tests/test_committee_contract.py:test_run_committee_session_*
from openinvest.utils.base_currency import cur_prefix
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.db.market_store import MarketStore
from openinvest.jobs.daily_report_builder import (
    TRANSLATOR_SYSTEM_PROMPT,
    assemble_full_report,
    build_gemini_prompt,
    build_translator_prompt,
    classify_asset_freshness,
    format_staleness_warning,
    parse_translator_output,
    portfolio_summary_text,
)
from openinvest.services.notifier import EmailDeliveryError, send_gmail_notification
from openinvest.services.symbol_map import normalize_symbol
from openinvest.utils.exchange_fee import (
    analyze_multi_timeframe,
    get_cost_report,
    get_history_data,
    get_macro_data,
)
from openinvest.utils.gold_price import format_gold_report, get_gold_snapshot
from openinvest.utils.quotes import get_quote, is_eastmoney_fund

# 数据陈旧阈值与硬熔断通过 load_config() 动态加载以支持运行时配置，env/默认只作 bootstrap

def get_stale_threshold_days() -> int:
    from openinvest.core.config import load_config
    return load_config().staleness.price_stale_days

def get_stale_hard_abort_days() -> int:
    from openinvest.core.config import load_config
    return load_config().staleness.hard_abort_stale_days

_MARKET_STORE = MarketStore()


def _get_last_close(
    symbol: str, label: str
) -> Tuple[Optional[float], Optional[int]]:
    """返回 (close_price, age_days)。

    age_days: 0=今天的价、N=N 天前的价、None=完全没数据。
    price=None 时调用方必须显式判空，绝不能用 0 兜底——0 进入估值算式
    会让 NDQ 总值变 0，Risk Officer 看到"集中度爆表"建议清仓，全是数据
    缺失导致的虚假信号。
    """
    df = get_history_data(symbol, "1d")
    if df.empty:
        df = get_history_data(symbol, "5d")
    if df.empty:
        log.warning("%s 数据缺失: %s", label, symbol)
        return None, None

    price = float(df["Close"].iloc[-1])

    # 算 staleness：DB 最新日期 vs. 今天
    latest_date_str = _MARKET_STORE.get_latest_date(symbol)
    if latest_date_str:
        try:
            latest = datetime.strptime(latest_date_str, "%Y-%m-%d").date()
            age_days = (datetime.now().date() - latest).days
        except Exception:
            age_days = None
    else:
        age_days = None
    return price, age_days


def _recent_gold_market_reference():
    """A witnessed futures price can support analysis when the CNY/g estimate is unavailable."""
    from openinvest.services.position_facts import build_market_reference
    from openinvest.utils.market_observation import observation_now, utc_time

    try:
        frame = get_history_data("GC=F", "5d")
        if frame is None or frame.empty or "Close" not in frame:
            return None
        now = observation_now()
        reference = build_market_reference("GC=F", frame=frame, current_price=frame["Close"].iloc[-1], as_of=now)
        stamp = utc_time(reference.get("asof"))
        if (reference["status"] == "qualified" and reference["unit"] == "oz" and reference["currency"] == "USD"
                and stamp is not None and timedelta(0) <= now - stamp < timedelta(days=1)):
            return reference
    except (AttributeError, KeyError, ValueError, TypeError, IndexError, RuntimeError, OSError) as exc:
        log.info("Gold futures market reference unavailable: %s", type(exc).__name__)
    return None


def _format_staleness(label: str, age_days: Optional[int]) -> str:
    """告警文本委托给 daily_report_builder（见 ADR-005）"""
    return format_staleness_warning(label, age_days, get_stale_threshold_days())


# _gather_relevant_insights 已迁移到 core/committee_runner.py:load_prior_insights
# (2026-05-16 三路径统一; 三 entry 不再各自实现一份)


def _portfolio_summary(
    pm: PortfolioManager,
    total_assets: float,
    current_prices: Dict[str, float],
    gold_reference=None,
) -> str:
    """用户上下文文本（基准币种），委托给 daily_report_builder（见 ADR-005）"""
    return portfolio_summary_text(pm, total_assets, current_prices,
                                  gold_reference=gold_reference, gold_reference_with_offset=True)


# 独立 challenge 用的第二意见 CLI，按优先级探测（agy 优先——各家 CLI 更替快，
# 谁的 agentic CLI 装了能用就用谁；gemini 保留兼容仍用它的环境）。
# INVEST_SECOND_OPINION_CLI 可强制指定二选一之外的命令名。
_SECOND_OPINION_CLI_CANDIDATES = ("agy", "gemini")

# 单个 CLI 参数受 Linux 内核 MAX_ARG_STRLEN=128KB 硬限（与 ARG_MAX/总长度无关，
# 超出直接 E2BIG）——agy 的 -p/--print 要求 prompt 是位置参数（不读 stdin），
# 持仓资产多时 cio_memos_combined 可能顶到这个限。留安全余量防御性截断。
_MAX_PROMPT_ARG_BYTES = 100_000


_MARKET_WIDE_EVENT_TYPES = frozenset({"macro", "policy", "geopolitical"})
_SEV_RANK = {"low": 1, "mid": 2, "high": 3}


def _load_asset_events(target_assets: list) -> Dict[str, list]:
    """D17：单股资产近 7 天已入库、severity≥mid 的资产专属事件 → {symbol: [event]}。

    资产专属 = 打标含本标的（含同公司跨市场代码），非宏观类（macro/policy/geopolitical），
    且打标的单一公司 ≤ 2 家（同公司各市场代码算一家；指数/ETF/商品不计）。severity 降序、
    同级新→旧；同一条新闻的多家转述（措辞相似度 ≥ 0.6）合成一条，计数记在 similar。
    **只给邮件渲染**：在委员会 session 之后读，不进委员会 / Gemini / 翻译官输入
    （tests/test_daily_report_asset_events.py 守）。任何失败 graceful → {}。
    """
    from difflib import SequenceMatcher

    from openinvest.services.symbol_map import is_single_stock, listing_aliases
    out: Dict[str, list] = {}
    try:
        from openinvest.db.event_store import EventStore
        from openinvest.services.embeddings import DEFAULT_DIM
        store = EventStore(embedding_dim=DEFAULT_DIM)
        for a in target_assets:
            sym = a["symbol"]
            if not is_single_stock(sym, tracks=a.get("tracks")):
                continue
            evs = [e for e in store.recall(sym, time_window_days=7, min_severity="mid", top_k=200,
                                           aliases=sorted(listing_aliases(sym)))
                   if e.get("event_type") not in _MARKET_WIDE_EVENT_TYPES
                   and len({listing_aliases(x) for x in e.get("affected_symbols") or []
                            if is_single_stock(x)}) <= 2]
            kept: list = []
            # ponytail: O(n²) 相似度去重，n ≤ recall 上限 200
            for e in sorted(evs, key=lambda e: -_SEV_RANK.get(e.get("severity"), 0)):
                claim = str(e.get("one_line_claim") or "").lower()
                twin = next((k for k in kept if SequenceMatcher(
                    None, str(k.get("one_line_claim") or "").lower(), claim).ratio() >= 0.6), None)
                if twin is None:
                    kept.append({**e, "similar": 1})
                else:
                    twin["similar"] += 1
            if kept:
                out[sym] = kept
    except Exception as e:  # noqa: BLE001  邮件附加信息，失败不阻断日报
        log.warning("资产专属事件读取失败 graceful: %s", e)
    return out


def _run_gemini_cli_review(prompt: str) -> str:
    override = os.getenv("INVEST_SECOND_OPINION_CLI")
    candidates = (override,) if override else _SECOND_OPINION_CLI_CANDIDATES
    cli_name = next((c for c in candidates if c and shutil.which(c)), None)
    if not cli_name:
        return (
            f"Skipped: 未找到可用的第二意见 CLI（尝试过 {'/'.join(candidates)}），"
            "检查 PATH 或设 INVEST_SECOND_OPINION_CLI"
        )
    cli_cmd = shutil.which(cli_name)
    log.info("[%s CLI] 正在生成第二意见...", cli_name)

    prompt_bytes = prompt.encode("utf-8")
    if len(prompt_bytes) > _MAX_PROMPT_ARG_BYTES:
        prompt = (
            prompt_bytes[:_MAX_PROMPT_ARG_BYTES].decode("utf-8", errors="ignore")
            + "\n\n[...超长截断，原文过大触发 CLI 参数长度限制...]"
        )

    try:
        if cli_name == "gemini":
            # gemini CLI：走 stdin（旧接口约定，无参数长度限制）
            result = subprocess.run(
                [cli_cmd], input=prompt,
                capture_output=True, text=True, timeout=240,
            )
        else:
            # agy CLI：-p/--print 要求 prompt 作为位置参数，不支持 stdin
            # （`agy -p ""` 配合 stdin 管道实测报 "empty prompt" 错误）。
            result = subprocess.run(
                [cli_cmd, "-p", prompt],
                capture_output=True, text=True, timeout=240,
            )
        if result.returncode != 0:
            return f"Error: {result.stderr.strip()}"
        return result.stdout.strip()
    except FileNotFoundError:
        return f"Skipped: {cli_name} CLI 不可用"
    except Exception as e:
        return f"Skipped: {e}"


# ----------------------------------------------------------------------

def _value_warnings(value_status: Dict[str, str]) -> List[str]:
    """fx.total_portfolio_value 的 status → 日报"数据可信度告警"行（缺汇率 / 缺价 / 按成本价计入）"""
    out: List[str] = []
    for key, st in value_status.items():
        if st == "missing_fx":
            out.append(f"\n⚠️ **{key} 折算 CNY 失败**（汇率拉不到），total_assets_cny 漏算这部分，"
                       f"集中度会偏高，请勿做大额操作。")
        elif st == "missing_price":
            out.append(f"\n⚠️ **{key} 实时价不可用且无成本价**，已从总资产排除，"
                       f"集中度会偏高，请勿据此做大额操作。")
        elif st == "cost_fallback":
            out.append(f"\n⚠️ **{key} 实时价不可用**，总资产里按成本价计入，市值和集中度是估算。")
    return out


def run(send_email: bool = True, include_report: bool = False, *, max_debate_rounds: int = 4, optional_model_reviews: bool = True) -> Dict[str, Any]:
    """send_email=False: 跳过邮件（宿主 agent 侧 cron 自己投递）；
    include_report=True: 返回值带 full_report（邮件正文原文）——默认不带，
    避免 scheduler 把整篇 markdown 写进 job_runs 日志。"""
    pm = PortfolioManager()
    store = pm.store
    today = datetime.now().strftime("%Y-%m-%d")

    target_assets = list(pm.strategy.get("target_assets", []))
    if not target_assets:
        return {"status": "skipped", "reason": "no_target_assets"}

    # 估值用的"主资产价格"专门给 NDQ 持仓估值用，不能依赖 target_assets 顺序。
    # 价格 None = 完全没数据（DB + scraper + yfinance 全失败），上层显式跳过该
    # 资产委员会而不是用 0 兜底；age_days = 数据陈旧多少天，超阈值要在 LLM 上下文
    # 里告警。
    data_warnings: list[str] = []   # 累积价格陈旧/缺失的警告，注入 portfolio_summary
    skipped_assets: set[str] = set()  # 完全没价的资产 → 跳过该资产 committee

    # 硬熔断：每个资产的"数据可信度"打标，最后用来判断是否所有资产都崩了
    # status: "fresh" | "stale" (软警告内) | "very_stale" (硬熔断阈值外) | "missing"
    asset_freshness: Dict[str, str] = {}

    def _classify_freshness(price: Optional[float], age_days: Optional[int]) -> str:
        # 委托给 builder 的 stateless 版本（同参数传入）
        return classify_asset_freshness(
            price, age_days, get_stale_threshold_days(), get_stale_hard_abort_days()
        )

    # 通用价格采集 (B3): 遍历 target_assets，按 kind 分发取价
    #   kind=etf/stock/fund/bond → yfinance close（_get_last_close）
    #   kind=metal              → 由下方 get_gold_snapshot 单独处理
    #   未识别 kind             → 也走 yfinance close（兜底）
    # 之前是写死 NDQ.AX 一个分支，fork 用户持有 510300.SS / AAPL 直接被静默跳过
    current_prices: Dict[str, float] = {}     # symbol → 当前价（per asset 币种）

    for asset_cfg in target_assets:
        sym = str(asset_cfg.get("symbol", ""))
        kind = str(asset_cfg.get("kind", ""))
        if not sym or sym == "GC=F" or kind == "metal":
            # GC=F 的 USD/oz 不能作为人民币克持仓的估值。旧配置可能没有 kind。
            continue
        price, age = _get_last_close(sym, sym)
        asset_freshness[sym] = _classify_freshness(price, age)
        if price is None:
            log.error("%s 价格获取完全失败，跳过 committee", sym)
            store.dream_event({"phase": "price_fetch_failed", "symbol": sym, "date": today})
            skipped_assets.add(sym)
            continue
        current_prices[sym] = price
        stale_msg = _format_staleness(sym, age)
        if stale_msg:
            data_warnings.append(stale_msg)
            store.dream_event({
                "phase": "price_stale", "symbol": sym, "age_days": age, "date": today,
            })

    rate_price, rate_age = _get_last_close("AUDCNY=X", "汇率")
    if rate_price is None:
        # 汇率拿不到比较罕见但仍要兜底——AUDCNY 的历史均值约 4.7 当作 sentinel
        # 避免直接抛异常让 daily_report 整体挂掉，但要明确告警 LLM
        #
        # 2026-05-19 (A4 修复)：4.7 是 **AUD 专用** 历史均值。当前 fork 用户都
        # 以 NDQ.AX(AUD) 为主要非 CNY 持仓，这条兜底只对他们生效。fork 用户主要
        # 持有 USD/EUR 等其他币种时，他们的 cost_currency 走 utils.fx.to_base 自动
        # 取汇率（USDCNY=X / EURCNY=X），跟这条 fallback 完全无关；total_assets_cny
        # 那段已经用 to_base 而不是 current_rate 折算非 AUD 持仓。
        # 不要把 4.7 推广成任意币种兜底——其他币种没汇率应直接 fail-loud 标 stale。
        log.warning("AUDCNY=X 完全失败，使用历史均值 4.7 兜底（AUD-only fallback）")
        store.dream_event({"phase": "price_fetch_failed", "symbol": "AUDCNY=X", "date": today})
        current_rate = 4.7
        data_warnings.append(
            "\n⚠️ **AUDCNY 汇率今日无法获取，使用历史均值 4.7 兜底（仅作 AUD 资产估值，"
            "其他币种走 utils.fx 自动汇率）**。汇率敏感的 AUD 估值可能偏差 ±5%，"
            "请勿据此做换汇决策。"
        )
    else:
        current_rate = rate_price
        stale_msg = _format_staleness("AUDCNY=X 汇率", rate_age)
        if stale_msg:
            data_warnings.append(stale_msg)
            store.dream_event({"phase": "price_stale", "symbol": "AUDCNY=X",
                               "age_days": rate_age, "date": today})

    # 计算总资产估算（给 Risk Officer 用）—— NDQ 跳过时不算它的市值
    user_status = pm.get_user_status(current_prices, current_rate)
    # 从 strategy.target_assets[gold] 拿 price_offset_pct，让估值与用户成本同口径
    # （audit financial C1: 之前 offset_pct=0.0 + spot_cny_per_gram 让浮盈系统性
    # 偏低 1-1.5%）
    gold_offset = 0.0
    has_gold = False
    for a in target_assets:
        if a.get("symbol") == "GC=F":
            has_gold = True
            gold_offset = float(a.get("price_offset_pct", 0.0) or 0.0)
            break
    # 只有真的跟踪 GC=F 才拉金价 + 盖 freshness——否则无金 fork 用户会得到幻影
    # asset_freshness["GC=F"]="fresh"：真实资产全 missing 时 all(deadly) 被它
    # 搅成 False，陈旧数据硬熔断失效，发出零 committee 的报告（CR 命中）。
    snap = get_gold_snapshot(offset_pct=gold_offset) if has_gold else None
    market_only = None
    if not has_gold:
        gold_now = 0.0
    elif snap is None:
        gold_now = 0.0
        market_only = _recent_gold_market_reference()
        if market_only:
            asset_freshness["GC=F"] = "fresh" if market_only["is_fresh"] else "stale"
            store.dream_event({"phase": "gold_valuation_unavailable", "symbol": "GC=F", "date": today})
            data_warnings.append(
                f"\n黄金人民币克价估值不可用。GC=F 美元/盎司市场参考时点为 {market_only['asof']}，"
                "可分析市场方向；银行报价、账户盈亏与执行数量待核。"
            )
        else:
            asset_freshness["GC=F"] = "missing"
            store.dream_event({"phase": "price_fetch_failed", "symbol": "GC=F", "date": today})
            skipped_assets.add("GC=F")
            data_warnings.append("\n黄金克价和可核期货行情均不可用，本次跳过黄金委员会。")
    else:
        gold_now = snap.bank_cny_per_gram  # 人民币克价估算，包含用户配置的渠道偏移。
        asset_freshness["GC=F"] = "stale" if snap.is_stale else "fresh"
        if snap.is_stale:
            cached = (getattr(snap, "source_observation", {}) or {}).get("provider") == "cached_futures_fx"
            phase = "gold_price_stale_fallback" if cached else "gold_reference_not_live"
            store.dream_event({"phase": phase, "date": today})
            basis = "采用最近缓存的期货和汇率" if cached else "期货与汇率未同时取得可核实时报价"
            data_warnings.append(f"\n黄金人民币克价仅作估值参考（{basis}），渠道实际买卖价待核。")

    # ================================================================
    # 硬熔断 (P0-6)：所有 target_asset 价格全废 → daily_report 整个跳过
    #
    # 触发条件：所有 asset 的 freshness 都是 "missing" 或 "very_stale"
    #          （即没有任何可信价格做决策）
    # 行为：
    #   - 不跑委员会（不烧 LLM token）
    #   - 不发邮件（避免发"一份基于垃圾数据的 verdict"出去）
    #   - 不写 daily/<date>.md verdict（避免污染历史）
    #   - 写 dream_event 留 audit trail
    #   - 返回 status="aborted_stale_data" 让 cron / scheduler 知道
    #
    # 不触发的情况（即使数据有问题）：
    #   - 部分资产 fresh + 部分 stale → 跑（跳过 stale 资产单独处理）
    #   - 全 stale 但都在 STALE_HARD_ABORT_DAYS 阈值内 → 跑（LLM 看到 warning）
    # ================================================================
    rated_assets = list(asset_freshness.keys())
    deadly = {"missing", "very_stale"}
    if rated_assets and all(asset_freshness[s] in deadly for s in rated_assets):
        hard_abort_days = get_stale_hard_abort_days()
        msg = (
            f"所有 {len(rated_assets)} 个目标资产数据全废："
            + ", ".join(f"{s}={asset_freshness[s]}" for s in rated_assets)
        )
        log.error("STALE DATA HARD ABORT: %s", msg)
        store.dream_event({
            "phase": "daily_report_aborted_stale",
            "reason": "all_assets_unusable",
            "asset_freshness": dict(asset_freshness),
            "abort_threshold_days": hard_abort_days,
            "date": today,
        })
        return {
            "status": "aborted",
            "reason": "stale_data_hard_abort",
            "asset_freshness": dict(asset_freshness),
            "abort_threshold_days": hard_abort_days,
            "skipped_assets": sorted(skipped_assets),
            "date": today,
            "next_step": (
                f"所有数据源都过时超 {hard_abort_days} 天或全失败。"
                "检查 yfinance 网络 / DB 是否被定期更新。强制跑（绕过熔断）："
                "INVEST_HARD_ABORT_STALE_DAYS=999 重跑。"
            ),
        }

    # B3 通用化总资产估算：遍历 holdings 按 kind/cost_currency 算
    # gold_now 仍是 GC=F 黄金的"含点差克价"，单独传进 current_prices
    if "GC=F" not in skipped_assets and gold_now > 0:
        current_prices["GC=F"] = gold_now
    prices_by_normalized_symbol = {normalize_symbol(sym): price for sym, price in current_prices.items()}
    for h in pm.holdings:
        sym = str(h.get("symbol", ""))
        if h.get("is_tracking_only") or sym in current_prices or sym in skipped_assets:
            continue
        # The strategy and ledger can use different spellings for the same listing.
        price = prices_by_normalized_symbol.get(normalize_symbol(sym))
        if price is not None:
            current_prices[sym] = price
            continue
        # 场外基金走 quote 层的东方财富净值，与 status / committee 路径同口径。
        if not is_eastmoney_fund(h):
            continue
        quote = get_quote(h)
        if quote is not None:
            current_prices[sym] = quote.price

    # 总资产走全仓库唯一实现 fx.total_portfolio_value（2026-10 基准币种第 1 步：这里原先自己算一份，
    # 缺价的持仓直接剔出分母，和 status / 委员会路径的"按成本价计入"不一致，集中度偏高）。
    # skipped_assets（行情过期熔断）照旧整个不计入。
    from openinvest.utils.base_currency import base_currency
    from openinvest.utils.fx import total_portfolio_value
    _base = base_currency()
    total_assets, value_status = total_portfolio_value(
        pm, current_prices, _base, exclude=tuple(skipped_assets))
    data_warnings.extend(_value_warnings(value_status))

    summary_sources = (snap,) if snap is not None and "GC=F" in current_prices else ()
    portfolio_summary = _portfolio_summary(pm, total_assets, current_prices, *summary_sources)
    # 邮件正文的总资产仍按人民币展示，基准币种化在第 2 步（展示层）
    total_assets_cny = total_assets if _base == "CNY" else total_portfolio_value(
        pm, current_prices, "CNY", exclude=tuple(skipped_assets))[0]
    if data_warnings:
        portfolio_summary += "\n\n=== 数据可信度告警 ===" + "".join(data_warnings)

    has_non_cny = any(a.get("currency", "CNY") != "CNY" for a in target_assets)

    # 摩擦成本（NDQ 才有，黄金没有）
    if has_non_cny:
        # 换汇摩擦只针对要换出去的人民币：可投额现在含外币现金（方案 A），外币部分不用换汇
        _cny_avail = max(0.0, user_status.cash_cny)
        _cap = user_status.max_single_invest_cny
        friction_report = get_cost_report(
            invest_cny=min(_cny_avail, _cap) if _cap > 0 else _cny_avail,
            spot_rate=current_rate,
        )
    else:
        friction_report = "N/A (本期无需换汇)"

    # 三路径统一架构：所有跨资产 prep (macro/event_brief multi 召回/regime/
    # market_data/prior_insights) 全部委托给 run_committee_session 一处实现，跟
    # Skill/Web 对齐。本函数只负责 cron-specific 后置: staleness 熔断、邮件渲染、
    # Gemini 第二意见、Dreaming append_daily、邮件发送。
    # 修复 2026-05-16 漂移: 此前 daily_report 自己手搓 multi-asset loop, 跟 Web 重复
    # 实现; event_brief 漂移在这条路径上出过事故
    target_symbols_to_run = [
        a["symbol"] for a in target_assets if a["symbol"] not in skipped_assets
    ]

    asset_committees: Dict[str, Dict[str, Any]] = {}
    macro_view = ""
    event_brief = ""
    # agent 模式（后端不调模型）：委员会已由宿主 Agent 逐个 prepare → submit，这里只读当天交卷；
    # 没交卷的标的列入 missing_verdicts（日报照出，但调用方必须当失败处理，绝不拿后端模型补跑）
    from openinvest.utils.llm import reasoning_by_agent
    agent_mode = reasoning_by_agent()
    missing_verdicts: List[str] = []

    if not target_symbols_to_run:
        log.error("所有 target_assets 都因 staleness 被 skip; session 不跑")
    elif agent_mode:
        from openinvest.core.committee_runner import load_submitted_committee
        for sym in target_symbols_to_run:
            rec = load_submitted_committee(sym, today)
            if rec is None:
                missing_verdicts.append(sym)
                skipped_assets.add(sym)
                store.dream_event({"phase": "committee_missing", "symbol": sym, "date": today})
                continue
            asset_committees[sym] = rec
        macro_view = next((r["macro_view"] for r in asset_committees.values() if r.get("macro_view")), "")
        if missing_verdicts:
            log.error("agent 模式：这些标的今天没有交卷 %s", missing_verdicts)
    else:
        from openinvest.core.committee_runner import run_committee_session

        log.info("run_committee_session 跑 %d 资产...", len(target_symbols_to_run))
        session = run_committee_session(
            symbols=target_symbols_to_run,
            max_debate_rounds=max_debate_rounds,
            portfolio_summary_override=portfolio_summary,  # 含 total_assets_cny + data_warnings
        )
        asset_committees = session["asset_committees"]
        macro_view = session["macro_view"]
        event_brief = session["event_brief"]

        # 单资产 session 失败 → 合并到 skipped_assets，并移出 asset_committees（失败项只有
        # {"error": ...}，没有 verdict / report）：下游每处只见真裁决，不必逐处判 skipped。
        # 此前末尾组装 result["verdicts"] 漏判，单资产失败就 KeyError 'verdict'，整份日报丢失。
        for sym, err in session.get("errors", {}).items():
            log.warning("%s 在 session 内失败: %s; 加入 skipped_assets", sym, err)
            skipped_assets.add(sym)
            asset_committees.pop(sym, None)
            store.dream_event({"phase": "committee_failed", "symbol": sym,
                               "error": err, "date": today})

        for sym, result in asset_committees.items():
            if sym in skipped_assets:
                continue
            v = result["verdict"]
            log.info(
                "  %s: %s (conf %.2f, dom %s, alloc %s%s)",
                sym, v["verdict"], v["confidence"], v["dominant_view"], cur_prefix(), v["alloc_cny"],
            )

    # 3) Gemini 第二意见（综合所有资产 verdicts）
    from openinvest.jobs.daily_report_builder import qualification_note
    from openinvest.core.decision_evidence import advice_qualified
    from openinvest.core.holder_direction import direction_projection
    review_blocked={sym for sym,entry in asset_committees.items() if qualification_note(entry["verdict"])}
    cio_memos_combined = "\n\n".join([
        f"### {a.get('display_name', a['symbol'])} ({a['symbol']})\n"
        f"{asset_committees[a['symbol']]['report'].cio_memo}"
        for a in target_assets
        if a["symbol"] not in skipped_assets and a["symbol"] in asset_committees and a["symbol"] not in review_blocked
    ])
    if snap is not None:
        gold_snapshot_text = format_gold_report(snap)
    elif market_only:
        gold_snapshot_text = f"黄金人民币克价估值不可用；GC=F 期货市场参考时点 {market_only['asof']}。"
    else:
        gold_snapshot_text = "黄金数据获取失败"
    # 2026-05-19 修复：market_snapshot 持久化段（line 455）引用 macro_data_report
    # 但之前从未赋值，NameError。补一行从 get_macro_data() 拉，给 daily/<date>.md
    # 的 market_snapshot section 用（跟 cron 邮件的 macro view 是同源数据）。
    macro_data_report = get_macro_data()
    # 修复 2026-05-16 漂移：Gemini prompt 委托给 builder 纯函数，
    # event_brief 注入 Gemini，让独立 challenge 看到完整上下文
    gemini_prompt = build_gemini_prompt(
        portfolio_summary=portfolio_summary,
        macro_view=macro_view,
        cio_memos_combined=cio_memos_combined,
        gold_snapshot_text=gold_snapshot_text,
        friction_report=friction_report,
        event_brief=event_brief,
    )
    # agent 模式后端不发起任何模型调用（Gemini/agy CLI 也是模型）——第二意见交给宿主 Agent
    final_decision_gemini = ("[QUALITY_ALERT] 存在未通过核验的资产提案，暂停第二意见，避免把审计原文转成操作建议。"
                            if review_blocked else "（agent 模式：第二意见由宿主 Agent 负责，后端不发起模型调用）"
                            if agent_mode else "附加复核未启用。" if not optional_model_reviews else _run_gemini_cli_review(gemini_prompt))

    # 3.5) 翻译官：人话解读（一次 LLM 调用；任何失败 graceful 回落
    # builder 内的确定性一句话，邮件照发）
    plain_summaries: Dict[str, str] = {}
    # t_inputs 构造是纯数据组装（不碰网络/LLM）——放在 try 外：verdict schema
    # 漂移抛的 KeyError/AttributeError 应该炸出来被看见，而不是被当"翻译官失败
    # graceful 回落"吞掉导致白话摘要从每封日报永久消失（#197 类，CR 命中）。
    # 裁决旁展示同类决议查表，不展示 CIO 自报 confidence（D10 P1，只改展示；
    # 自报原数照常进 transcript / daily 摘要 / 返回值）
    from openinvest.jobs.review_calc import confidence_display
    from openinvest.jobs.verdict_review import load_confidence_lookup
    confidence_lookup = load_confidence_lookup()
    t_inputs = []
    for a in target_assets:
        sym = a["symbol"]
        if sym in skipped_assets or sym not in asset_committees:
            continue
        r = asset_committees[sym]
        v = r["verdict"]
        if qualification_note(v):continue  # Never let a translator turn an audit proposal into advice.
        defense_note = ""
        if v.get("_original_verdict") and v["_original_verdict"] != v["verdict"]:
            _dca = v.get("_defense_dca")
            if _dca == "tranche":
                reason = (f"高 VIX/ATR 防御期，黄金买入改强制分批 DCA，本次只放行"
                          f"约 1/3（第 {v.get('_defense_dca_tranche_idx', 1)} 批）")
            elif _dca and str(_dca).startswith("blocked"):
                reason = "高 VIX/ATR 防御期，黄金买入分批，本批未满间隔/配额暂缓（等下一批）"
            else:
                reason = (v.get("_defense_downgrade") and "VIX/ATR 快崩哨兵拦截买入") or \
                         (v.get("_original_trim_reason") == "concentration"
                          and v.get("_concentration_lens") == "disabled"
                          and "集中度 lens 已按 config 关闭，不因超配减仓") or \
                         (v.get("_sanity5_reason") and "TRIM 没给合格买回点被否") or "防御规则"
            defense_note = (f"CIO 原始结论 {v['_original_verdict']}"
                            f"（建议金额 {cur_prefix()}{v.get('_original_alloc', v['alloc_cny'])}），"
                            f"{reason}，最终改为 {v['verdict']}")
        path_lines = [ln for ln in (r.get("path_reference") or "").splitlines()
                      if ln.startswith("- ")]
        t_inputs.append({
            "symbol": sym,
            "display_name": a.get("display_name", sym),
            # 翻译官只拿查表（不给自报数，免得它把自报复述成"把握"）
            "verdict_line": (f"{v['verdict']}，"
                             f"{confidence_display(v, confidence_lookup, with_raw=False)}，"
                             f"建议金额 {cur_prefix()}{v['alloc_cny']}"),
            "defense_note": defense_note,
            "path_lines": path_lines,
            "cio_memo": r["report"].cio_memo,
        })
    if t_inputs and not agent_mode and optional_model_reviews:
        # 只有 LLM 调用 + 输出解析在 graceful 守卫内（外部依赖才配 graceful）
        try:
            from openinvest.capabilities.sdk_agent import SDKAgent
            translator = SDKAgent(
                system_prompt=TRANSLATOR_SYSTEM_PROMPT,
                enable_tools=False, temperature=0.3,
            )
            raw = translator.run(build_translator_prompt(t_inputs))
            plain_summaries = parse_translator_output(raw)
            log.info("翻译官人话解读: %d/%d 资产", len(plain_summaries), len(t_inputs))
        except Exception as e:  # noqa: BLE001  翻译官失败不阻断邮件
            log.warning("翻译官失败 graceful 回落确定性一句话: %s", e)

    # 4) 拼报告（委托给 builder 的纯函数）
    # 纪律台账(只读聚合,零 LLM;失败不阻断报告)
    try:
        from openinvest.services.discipline import render_discipline_md
        discipline_md = render_discipline_md()
    except Exception as e:  # noqa: BLE001
        log.warning(f"纪律台账渲染失败 graceful: {e}")
        discipline_md = ""

    # 账户业绩（TWR/XIRR/回撤/vs 基准，账本重放 + 行情库；零 LLM；失败不阻断报告）
    try:
        from openinvest.services.account_performance import (
            build_account_performance, render_performance_md,
        )
        performance_md = render_performance_md(build_account_performance(pm))
    except Exception as e:  # noqa: BLE001
        log.warning(f"账户业绩渲染失败 graceful: {e}")
        performance_md = ""

    # send_email=False 只会是宿主 agent cron（cmd_daily_report）调用——报告投递去
    # Discord/Weixin/QQ 等聊天平台，走无 HTML 的 chat 变体。
    render_target = "email" if send_email else "chat"

    # 今日持仓归因（每持仓涨跌 / 对组合贡献 / 汇率 / 对比基准 + 近 7 天事件 + 未来 7 天财报·除息；
    # 持仓行情 / 汇率 / 事件只读本地库，联网仅日历与基准刷新（后者每天一次、通常账户业绩段已刷过）；
    # 零 LLM；失败不阻断报告，子步骤失败在段内降级为 n/a）
    try:
        from openinvest.services.holdings_digest import build_holdings_digest, render_digest_md
        holdings_digest_md = render_digest_md(build_holdings_digest(pm, today=today), render_target)
    except Exception as e:  # noqa: BLE001
        log.warning(f"今日持仓归因渲染失败 graceful: {e}")
        holdings_digest_md = ""

    # 裁决中性度：读最近一次复盘落的聚合（零 LLM；没复盘过 / 读失败 → None → 报告不出这行）
    from openinvest.jobs.verdict_review import load_neutrality
    neutrality = load_neutrality()

    # D17：委员会 / Gemini / 翻译官都已跑完才读——只进邮件，不进任何 LLM 输入
    asset_events = _load_asset_events(target_assets)

    full_report = assemble_full_report(
        today=today,
        macro_view=macro_view,
        gold_snapshot_text=gold_snapshot_text,
        friction_report=friction_report,
        target_assets=target_assets,
        asset_committees=asset_committees,
        skipped_assets=skipped_assets,
        total_assets_cny=total_assets_cny,
        final_decision_gemini=final_decision_gemini,
        plain_summaries=plain_summaries,
        discipline_md=discipline_md,
        performance_md=performance_md,
        holdings_digest_md=holdings_digest_md,
        render_target=render_target,
        asset_events=asset_events,
        confidence_lookup=confidence_lookup,
        neutrality=neutrality,
    )

    if missing_verdicts:
        # 渲染层把 skipped 一律写成"数据缺失"——没交卷要单独、置顶说清楚
        full_report = (f"> ⚠️ 今天这些标的没有委员会裁决（agent 模式下由宿主 Agent 交卷，未收到）："
                       f"{', '.join(missing_verdicts)}。本日报不含它们的裁决。\n\n{full_report}")

    from openinvest.services.decision_quality import render as render_decision_quality
    quality_text = render_decision_quality(store.root)
    if quality_text:
        full_report = quality_text + "\n\n" + full_report

    # 5) Append 给 Dreaming（被跳过的资产标 N/A）
    daily_block = f"**委员会摘要**\n\n- 宏观: {macro_view[:200]}\n\n**资产裁决**:"
    for a in target_assets:
        sym = a["symbol"]
        if sym in missing_verdicts:
            daily_block += f"\n- {a.get('display_name', sym)} ({sym}): MISSING（Agent 未交卷）"
            continue
        if sym in skipped_assets:
            daily_block += f"\n- {a.get('display_name', sym)} ({sym}): SKIPPED（数据缺失）"
            continue
        v = asset_committees[sym]["verdict"]
        review=v.get("reasoning_review") or {}
        blocked=qualification_note(v)
        daily_block += (
            f"\n- {a.get('display_name', sym)} ({sym}): "
            f"{blocked+'；原提案仅供审计: ' if blocked else ''}{v['verdict']} "
            f"(decision_status={v.get('decision_status','legacy_unverified')}, reasoning_review={review.get('status','not_provided')}, "
            f"conf {v['confidence']:.2f}, alloc {cur_prefix()}{v['alloc_cny']})"
        )
    store.append_daily("committee_report", daily_block, date=today)
    store.append_daily(
        "market_snapshot",
        f"```\n{macro_data_report}\n\n{gold_snapshot_text}\n\n{friction_report}\n```",
        date=today,
    )

    # 6) 发邮件
    # committee 结果已经持久化到 .committee/<date>/ 和 daily/<date>.md，邮件
    # 失败不应该让整个 job 状态变成 failed —— 但必须能在 return value 和审计日志
    # 里看到 email 失败这件事，让外部监控（看 dream_event）能告警。
    email_status: Dict[str, Any] = {"sent": False, "receiver": "", "error": None, "skipped": True}
    if send_email:
        try:
            receiver = send_gmail_notification(full_report, report_date=today)
            email_status = {
                "sent": bool(receiver),
                "receiver": receiver,
                "error": None,
                "skipped": not receiver,  # 凭据缺失等于故意 skip
            }
        except EmailDeliveryError as e:
            if getattr(e, 'delivery_deferred', False):
                email_status = {'sent':False, 'receiver':'', 'error':None, 'skipped':False,
                                'deferred':True, 'reason':str(e)}
            else:
                email_status = {"sent": False, "receiver": "", "error": str(e), "skipped": False}
                log.error("Email delivery failed (committee 已落盘，job 仍标 success): %s", e)
                store.dream_event({
                    "phase": "email_delivery_failed",
                    "date": today,
                    "error": str(e),
                })

    result: Dict[str, Any] = {
        "status": "degraded" if skipped_assets or missing_verdicts or review_blocked else "success",
        "date": today,
        "assets": [a["symbol"] for a in target_assets],
        "skipped_assets": sorted(skipped_assets),
        # agent 模式：目标标的里今天没交卷的（调用方必须当失败处理）
        "missing_verdicts": missing_verdicts,
        "data_warnings": data_warnings,
        "email": email_status,
        "verdicts": {
            sym: {
                "verdict": r["verdict"]["verdict"],
                "confidence": r["verdict"]["confidence"],
                "alloc_cny": r["verdict"]["alloc_cny"],
                "decision_status":r["verdict"].get("decision_status","legacy_unverified"),
                "reasoning_review":r["verdict"].get("reasoning_review") or {"status":"not_provided"},
                "current_advice_valid":advice_qualified(r["verdict"]),
                "holder_direction_display":direction_projection(r["verdict"],personal_only=True),
                "decision_id":r["verdict"].get("decision_id"),
            }
            for sym, r in asset_committees.items()
        },
    }
    if include_report:
        result["full_report"] = full_report
    return result


def _report_exit_code(result: Dict[str, Any]) -> int:
    """退出码契约：邮件真发出 → 0；其余(发送失败/无收件人/no_target_assets 早返回)→ 1。
    自托管(GitHub Actions)唯一反馈通道是邮件 —— 没发出就必须红勾，否则委员会跑了、token
    烧了、收件箱空、用户零感知(配错 Gmail 应用密码会每天静默烧)。"""
    return 0 if (result.get("email") or {}).get("sent") is True else 1


if __name__ == "__main__":
    # 仅影响 `python -m jobs.daily_report`(CLI/Actions)；APScheduler cron 走 run() 不受影响。
    import json as _json
    import sys as _sys
    _r = run()
    print(_json.dumps(_r, ensure_ascii=False, default=str))
    _sys.exit(_report_exit_code(_r))
