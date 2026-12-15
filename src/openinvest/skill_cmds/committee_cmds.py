"""committee_cmds —— 投资委员会相关 skill 子命令

逐字搬运自 scripts/skill.py：
- cmd_prepare_committee：输出 Committee brief（Coordinator 路径，Claude 扮演 4 角色）。
- cmd_run_committee：Direct 路径，调 core.committee_runner 一键跑完拿 verdict。
- cmd_save_committee：把 stdin transcript 落盘。

本模块定义自有 ROOT —— cmd_run_committee 在模块全局读 ROOT 拼 transcript_path，
patch 必须命中本模块的 ROOT（见 monkeypatch 重定向说明）。
core.committee_runner 是 service layer，allow_indirect_imports 合法（不直 import core.committee）。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

from openinvest.utils.symbols import safe_symbol, symbol_format_hint
from openinvest.skill_cmds._helpers import _print_json, _read_json_object
from openinvest.paths import INVEST_ROOT

# 本模块需自有 ROOT：cmd_run_committee 在全局读 ROOT 拼 transcript_path
ROOT = INVEST_ROOT

__all__ = [
    "cmd_autopilot_daily",
    "cmd_daily_report",
    "cmd_ibkr_autopilot",
    "cmd_prepare_committee",
    "cmd_research_bundle",
    "cmd_warm_research_cache",
    "cmd_export_research_cache",
    "cmd_merge_research_cache",
    "cmd_run_committee",
    "cmd_save_committee",
]


def cmd_daily_report(args: argparse.Namespace) -> None:
    """完整日报管道（多资产委员会 + Gemini 第二意见 + 翻译官 + 纪律台账），
    stdout 输出与邮件正文同源的 markdown（assemble_full_report）——宿主 agent
    侧 cron 原样投递用（Hermes `--no-agent --script` / OpenClaw cron）。不发邮件。
    熔断 / no_target_assets 早返回时无报告可发 → 输出结构化 JSON，让 cron
    投递的是失败原因而不是空白。"""
    from openinvest.jobs.daily_report import run

    result = run(send_email=False, include_report=True)
    report = result.get("full_report")
    if report:
        if getattr(args, "only_actionable", False):
            import re
            verdicts = re.findall(r"\*\*(?:裁决|Verdict)\*\*:\s*([A-Z]+)", report)
            incomplete = any(result.get(key) for key in ("missing_verdicts", "skipped_assets", "data_warnings"))
            unhealthy = result.get("status") not in (None, "ok", "success")
            if not incomplete and not unhealthy and verdicts and set(verdicts) == {"HOLD"} and "[QUALITY_ALERT]" not in report and "DATA_UNTRUSTED" not in report:
                return
        # cli.main 把 sys.stdout 重定向到了 stderr（防 utils noise），真输出走 __stdout__
        real_stdout = getattr(sys, "__stdout__", sys.stdout)
        real_stdout.write(report if report.endswith("\n") else report + "\n")
        real_stdout.flush()
    else:
        _print_json(result)


def cmd_quality_status(_: argparse.Namespace) -> None:
    from openinvest.utils.advisory import is_advisory_mode
    if is_advisory_mode():
        _print_json({"status": "error", "error": "personal quality records are unavailable in advisory mode"})
        return
    from openinvest.services.integrity_status import status
    _print_json(status())


def cmd_autopilot_daily(_: argparse.Namespace) -> None:
    """模拟账户一站式日流程（给没有 scheduler 的第二个 INVEST_HOME 用 cron 跑，experiments/paper_autopilot/）：
    daily_report（不发邮件）→ paper_autopilot（按当日裁决模拟成交）→ verdict_review（复盘）。
    三段各自隔离失败（一段抛异常不挡后面），输出 JSON；有任何一段抛异常则退出码 1。
    autopilot.enabled 关着时第二段是 no-op。"""
    from openinvest.jobs import daily_report, paper_autopilot, verdict_review

    out, failed = {}, False
    for name, fn in (("daily_report", lambda: daily_report.run(send_email=False)),
                     ("paper_autopilot", paper_autopilot.run),
                     ("verdict_review", verdict_review.run)):
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001
            out[name] = {"status": "error", "error": f"{type(e).__name__}: {e}"}
            failed = True
    _print_json(out)
    if failed:
        sys.exit(1)


def cmd_ibkr_autopilot(args: argparse.Namespace) -> None:
    """盈透实盘 autopilot（jobs/ibkr_autopilot.py，**下真单**；ibkr.enabled 关着时全是 no-op，dry_run 时只试算）。
    phase=pick / decide / submit / reconcile 单跑一段；status / news / brief 只读；committee = daily_report（不发邮件）→
    verdict_review；daily = pick（周一或名单为空）→ daily_report → decide（LLM）→ submit → verdict_review。
    常驻会话驱动时用 brief 看上下文、pick --picks / decide --orders 交自己写的 JSON（同一套校验），--batch 给盘中追加批次。
    输出 JSON；任一段 error / halted 或抛异常 → 邮件 + 退出码 1。"""
    from openinvest.jobs import ibkr_autopilot

    syms = [x.strip().upper() for x in (args.symbols or "").split(",") if x.strip()] or None
    # 常驻会话交 JSON：优先读文件（--orders-file / --picks-file），免得在 shell 里拼引号
    if args.orders_file:
        args.orders = Path(args.orders_file).read_text(encoding="utf-8")
    if args.picks_file:
        args.picks = Path(args.picks_file).read_text(encoding="utf-8")
    stages = {
        "pick": [("pick", lambda: ibkr_autopilot.pick(force=args.force, picks_json=args.picks))],
        "decide": [("decide", lambda: ibkr_autopilot.decide(orders_json=args.orders, batch=args.batch))],
        "submit": [("submit", lambda: ibkr_autopilot.submit(batch=args.batch))],
        "reconcile": [("reconcile", ibkr_autopilot.reconcile)],
        "status": [("status", ibkr_autopilot.status)],
        "news": [("news", lambda: ibkr_autopilot.news(syms, days=args.days, article=args.article))],
        "news_check": [("news_check", ibkr_autopilot.news_check)],
        "brief": [("brief", lambda: ibkr_autopilot.brief(args.kind))],
    }
    if args.phase in ("daily", "committee"):
        from openinvest.jobs import daily_report, verdict_review
        stages["committee"] = [("daily_report", lambda: daily_report.run(send_email=False)),
                               ("verdict_review", verdict_review.run)]
        stages["daily"] = [("pick", lambda: ibkr_autopilot.pick(force=args.force)),
                           ("daily_report", lambda: daily_report.run(send_email=False)),
                           ("decide", ibkr_autopilot.decide),
                           ("submit", ibkr_autopilot.submit),
                           ("verdict_review", verdict_review.run)]
    out = {}
    for name, fn in stages[args.phase]:
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001
            out[name] = {"status": "error", "error": f"{type(e).__name__}: {e}"}
    _print_json(out)
    # 返回 error / halted（账户不符、STOP、选股全废……）也算失败：cron 只看退出码，没人盯日志 → 发邮件 + 退出码 1
    problems = {n: r for n, r in out.items() if isinstance(r, dict) and r.get("status") in ("error", "halted")}
    if problems:
        ibkr_autopilot.notify_failure(args.phase, problems)
        sys.exit(1)


# ---------- prepare_debate ----------

# _gather_relevant_insights 已移到 core/committee_runner.py:load_prior_insights
# 作为 shared loader (2026-05-16 三路径统一; 三 entry 不再各自实现一份)


def cmd_warm_research_cache(args: argparse.Namespace) -> None:
    from openinvest.services.chronos_cache import CORE_WARM_SYMBOLS, export_chronos_cache, warm_chronos_cache
    from openinvest.services.symbol_map import normalize_symbol

    preset = CORE_WARM_SYMBOLS if args.preset == "core50" else ()
    selected = {}
    for symbol in (*preset, *(args.symbols or ())):
        selected.setdefault(normalize_symbol(symbol), symbol)
    if not selected:
        print("research-cache warm 至少需要 --symbols 或 --preset", file=sys.stderr)
        raise SystemExit(2)

    symbols = list(selected.values())
    results = warm_chronos_cache(symbols, device=args.device)
    output = {"chronos_bolt": results}
    usable = sum(result["status"] in ("warmed", "hit") for result in results.values())
    unavailable = sum(result["status"] == "unavailable" for result in results.values())
    if usable == 0 or (unavailable and not args.allow_partial):
        _print_json(output)
        raise SystemExit(1)
    if args.export_dir is not None:
        output["export"] = export_chronos_cache(args.export_dir, symbols=symbols)
    _print_json(output)


def cmd_export_research_cache(args: argparse.Namespace) -> None:
    from openinvest.services.chronos_cache import export_chronos_cache

    _print_json(export_chronos_cache(args.out_dir, symbols=args.symbols))


def cmd_merge_research_cache(args: argparse.Namespace) -> None:
    from openinvest.services.chronos_cache import merge_chronos_cache

    try:
        summary = merge_chronos_cache(args.input_dir, allowed_symbols=args.allowed_symbols)
    except ValueError as exc:
        _print_json({"status": "error", "error": str(exc)})
        raise SystemExit(1) from None
    _print_json(summary)


def cmd_research_bundle(args: argparse.Namespace) -> None:
    from openinvest.services.research_bundle import get_research_bundle, resolve_research_view

    if args.operation == "publish":
        from openinvest.services.research_publisher import publish_research_bundle
        from openinvest.services.research_price_models import ResearchModelsUnavailable

        try:
            result = publish_research_bundle(
                args.archive, as_of=args.as_of.isoformat(), version=args.version, author=args.author,
                expires_at=args.expires_at, signing_key=args.signing_key, output_dir=args.output_dir,
                models=args.model,
            )
        except ResearchModelsUnavailable as exc:
            _print_json({"status": "error", "error": str(exc)})
            raise SystemExit(1) from None
        _print_json(result)
        return
    if args.operation == "get":
        _print_json(get_research_bundle(args.universe_id, args.as_of, args.version))
        return
    use = args.use if args.operation == "resolve" else "advice"
    view = resolve_research_view(_read_json_object(args.bundle_ref), args.as_of, use)
    if args.operation == "resolve":
        _print_json(view)
        return
    from openinvest.calc.research_plan import preview_constrained_plan

    _print_json(preview_constrained_plan(
        view, _read_json_object(args.account_snapshot), _read_json_object(args.user_policy),
    ))


def cmd_prepare_committee(args: argparse.Namespace) -> None:
    """输出 Investment Committee brief — 含项目原生 prompt + 用户上下文，给 Claude 扮演 4 角色

    计算体在 core/committee_runner.py:prepare_committee_brief（与
    POST /api/committee/prepare 共享，coordinator 路径的 prep 不再由 entry 手搓）
    """
    from openinvest.core.committee_runner import prepare_committee_brief
    path = getattr(args, "research_bundle_ref", None)
    model = getattr(args, "model", "")
    options: dict[str, Any] = {
        "provider": getattr(args, "provider", "agent") if model else "agent",
        "model": model,
        "research_bundle_ref": _read_json_object(path) if path else None,
    }
    if getattr(args, "jawz_as_of", None) is not None:
        options["jawz_as_of"] = args.jawz_as_of
    _print_json(prepare_committee_brief(args.symbol, **options))


# ---------- run_committee (Direct path — 给非 Claude agent 用) ----------

def cmd_run_committee(args: argparse.Namespace) -> None:
    """一键跑完委员会，返回最终 verdict JSON。

    与 `prepare_committee` + Claude spawn 4 subagent 的 Coordinator 路径不同：
    这个命令直接调 backend `core.committee.run_committee`（DeepSeek-Chat 跑 4 角色），
    任何 agent（Cursor / Cline / Codex / DeepSeek-based / 普通 Python 脚本）一次
    调用就能拿到完整 verdict。**需要 DEEPSEEK_API_KEY**——同 daily_report cron。

    特性：
    - Stage 0 同日检查：今天跑过了直接读历史 transcript 不重跑（可加 --force 强跑）
    - 整个委员会落盘到 memory/.committee/<date>/<asset>.md（带 Provider: deepseek (skill direct)）
    - 输出 JSON：verdict + confidence + 完整 CIO memo + transcript 路径
    """
    import os

    from openinvest.core.committee_runner import run_committee_session
    from openinvest.core.portfolio_manager import PortfolioManager
    from openinvest.utils.advisory import require_research_account

    ref_path = getattr(args, "research_bundle_ref", None)
    try:
        require_research_account(ref_path)
    except ValueError as exc:
        _print_json({"status": "error", "error": str(exc)})
        sys.exit(1)
    bundle_ref = _read_json_object(ref_path) if ref_path else None
    pm = PortfolioManager()
    target = next(
        (a for a in pm.strategy.get("target_assets", []) if a["symbol"] == args.symbol),
        None,
    )
    if target is None:
        _print_json({
            "status": "error",
            "error": f"asset {args.symbol} not in strategy.target_assets" + symbol_format_hint(args.symbol),
            "hint": "先把 symbol 加进 strategy.md target_assets，见 references/adding-assets.md",
        })
        sys.exit(1)

    # Stage 0：同日检查（Skill-only 行为，必须在调 session 之前）
    today = datetime.now().strftime("%Y-%m-%d")
    # 注意：backend core/committee.py:_persist_committee_to_memory 用 re.sub
    # 把 symbol 里的非 alnum 字符替换成 _（如 "GC=F" → "GC_F.md"）。这里必须
    # 用同款转换，否则 transcript_path.exists() 永远返回 False，cmd_run_committee
    # 输出的 transcript_path 字段就是空字符串（Fresh Claude 端到端测试发现）
    safe_sym = safe_symbol(args.symbol)
    transcript_path = ROOT / "memory" / ".committee" / today / f"{safe_sym}.md"
    from openinvest.core.decision_ledger import is_unclear, llm_failure_reason, parse_committee_file, parse_committee_text, research_receipt
    cached_text = transcript_path.read_text(encoding="utf-8") if transcript_path.exists() else None
    cached_parsed = parse_committee_text(cached_text) if cached_text is not None else None
    # CIO 没出裁决（UNCLEAR）的记录不当缓存，直接重跑；部分角色失败的照常命中但带 degraded
    from openinvest.core.decision_evidence import current_decision
    from openinvest.utils.llm import get_llm_config_safe
    if (transcript_path.exists() and not args.force and not is_unclear(cached_parsed)
            and current_decision(ROOT / "memory", (cached_parsed or {}).get("input_health", {}), args.symbol,
                                 verdict=cached_parsed, expected_model=get_llm_config_safe()[2], transcript=cached_text,
                                 expected_research_bundle_ref=bundle_ref)):
        from openinvest.capabilities.committee.i18n import bilingual
        from openinvest.jobs.review_calc import confidence_display
        from openinvest.jobs.verdict_review import load_confidence_lookup
        parsed = cached_parsed
        transcript_path = ROOT / "memory" / ".evidence/transcripts" / f"{parsed['input_health']['decision_id']}.md"
        _print_json({
            "status": "cached",
            "decision_id": parsed["input_health"]["decision_id"],
            "context_id": parsed["input_health"]["context_id"],
            "current_advice_valid":True,
            "trade_authorized":False,
            "reason": bilingual(
                "今天已经跑过这个资产了；用 --force 重跑",
                "This asset already ran today; pass --force to rerun.",
            ),
            "transcript_path": str(transcript_path),
            "transcript_md": cached_text,
            **research_receipt(parsed["input_health"]),
            # 与 fresh 路径 / MCP run_committee cached 同款
            "confidence_lookup": (confidence_display(parsed, load_confidence_lookup(), with_raw=False)
                                  if parsed else None),
            **({"degraded": llm_failure_reason(parsed)} if llm_failure_reason(parsed) else {}),
        })
        return

    # LLM key 闸放在同日 cache 之后：命中缓存只读 transcript，不调 LLM，没 key 也该能读
    # LLM_API_KEY（通用）或 DEEPSEEK_API_KEY（向后兼容）都接受
    if not (os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY")):
        _print_json({
            "status": "error",
            "error": "LLM_API_KEY / DEEPSEEK_API_KEY 未设。Direct 路径必须有 LLM key。",
            "hint": (
                "走 Coordinator 路径（在 Claude Code 里用 prepare_committee + spawn"
                " subagent）不需要 key。或在 .env 里加 LLM_API_KEY（推荐）或"
                " DEEPSEEK_API_KEY 后重试。"
            ),
        })
        sys.exit(1)

    # 三路径统一架构：所有 prep（macro/wealth/event_brief/regime/portfolio_summary/
    # prior_insights）全部委托给 run_committee_session 一处实现，跟 Web/Cron 对齐。
    # 修复 2026-05-16 漂移: 历史上 Skill 直接调 run_committee，自己手搓 prep,
    # 没传 event_brief 给 macro / 没用 multi 召回 / portfolio_summary 是简化版
    session = run_committee_session(
        symbols=[args.symbol],
        max_debate_rounds=args.max_rounds,
        progress_callback=None,  # CLI 不需要 SSE 进度
        research_bundle_ref=bundle_ref,
    )

    asset_result = session["asset_committees"].get(args.symbol, {})
    if "error" in asset_result:
        _print_json({
            "status": "error",
            "error": asset_result["error"],
            "hint": "session 内单资产失败，检查行情数据 / DEEPSEEK_API_KEY",
        })
        sys.exit(1)

    verdict = asset_result.get("verdict", {})
    transcript_path = (ROOT / "memory" / ".evidence/transcripts" / f"{verdict['decision_id']}.md"
                       if verdict.get("decision_id") else None)
    failure = llm_failure_reason({"verdict": verdict.get("verdict"), "input_health": asset_result.get("input_health")})
    if failure and str((verdict or {}).get("verdict") or "").upper() == "UNCLEAR":
        _print_json({
            "status": "error",
            "error": f"委员会没跑成：{failure}",
            "hint": "多半是 LLM 调用失败（key / 额度 / 参数），先跑 doctor；失败记录已存档但不会当缓存。",
            "transcript_path": str(transcript_path) if transcript_path else "",
        })
        sys.exit(1)
    report = asset_result.get("report")
    cio_memo = report.cio_memo if report is not None else ""
    from openinvest.capabilities.committee.i18n import get_invest_lang
    lang = get_invest_lang()

    # GUI/NapCat 已退役（2026-07-05）——登记入口统一为 CLI 子命令 / MCP 工具
    if lang == "en":
        cio_render_hint = (
            "⚠️ The `cio_memo` field is a Markdown string. Render it directly as Markdown instead of printing the full JSON blob."
        )
        next_step = (
            f"{cio_render_hint}\n\n"
            "A verdict has been generated. If the user agrees, follow these three steps:\n"
            "1) The user opens their broker or banking app and places the real order using the verdict's alloc_cny amount (in the currency named by alloc_currency, CNY if absent) and symbol "
            "(openInvest does not connect to exchanges; it only produces decisions)\n"
            "2) Come back and record the trade with the CLI `buy`/`sell` subcommands or the MCP `buy`/`sell` tools\n"
            "3) Use `record_execution` to report whether a trade occurred. Use `record_feedback` for the user's response to the recommendation.\n\n"
            "**Do not write to memory/ directly.** All state changes must go through audited entry points."
        )
    else:
        cio_render_hint = (
            "⚠️ `cio_memo` 字段是 Markdown 字符串（含 `## verdict` `**confidence**` 等格式），"
            "**直接当 Markdown 渲染给用户看**，不要把整个 JSON 原样打印。"
        )
        next_step = (
            f"{cio_render_hint}\n\n"
            "已生成 verdict。如果用户同意，按三步走：\n"
            "1) 用户打开自己的证券/银行 App，按 verdict 的 alloc_cny 金额（币种见 alloc_currency，缺省 CNY）+ symbol 真实下单"
            "（openInvest 不接交易所，只做决策）\n"
            "2) 回来登记这笔：CLI `buy`/`sell` 子命令或 MCP `buy`/`sell` 工具\n"
            "3) 用 `record_execution` 回报是否成交，用 `record_feedback` 记录用户对建议的表态。\n\n"
            "**不要直接写 memory/**——所有状态变更必须走带审计的入口。"
        )

    from openinvest.core.decision_evidence import advice_qualified
    from openinvest.core.holder_direction import current_public_verdict, display_text
    qualified=advice_qualified(verdict)
    amount=verdict.get('alloc_cny') or 0
    actionable=(verdict.get('verdict') in {'BUY','ACCUMULATE'} and amount>0) or (verdict.get('verdict') in {'TRIM','SELL'} and amount<0)
    if not qualified:
        next_step=cio_render_hint+('\n\nThis proposal requires review. Do not place or record a trade from its raw direction; inspect the qualification errors and preserved evidence.' if lang=='en' else
            '\n\n本提案待复核。不得按原始买卖方向下单、推算数量或登记执行；先查看资格错误及已封存证据。')
    elif not actionable:
        next_step=cio_render_hint+('\n\nNo executable amount was proposed. Continue the registered monitoring/review conditions; do not invent an order.' if lang=='en' else
            '\n\n本次没有可执行金额。继续已登记的监控与复核条件，不自行补造订单。')
    public = current_public_verdict(ROOT / 'memory',args.symbol,verdict)
    if public.get('qualification_reason')=='superseded_or_stale':
        qualified=False
        cio_memo=''
        next_step='当前没有可展示的持仓判断。'
    elif (projected := display_text(verdict)):
        cio_memo = projected
        next_step = projected
    elif not qualified and verdict.get('decision_status') in ('REVIEW_REQUIRED','DATA_UNTRUSTED'):
        cio_memo = '审核未通过，当前无法提供已核验的持仓方向。' if lang!='en' else 'Current exposure guidance is unavailable.'
    from openinvest.jobs.review_calc import confidence_display
    from openinvest.jobs.verdict_review import load_confidence_lookup
    _print_json({
        "status": "ok" if qualified else "review_required",
        "decision_id": verdict.get("decision_id"),
        "context_id": verdict.get("context_id"),
        "current_advice_valid":qualified,
        "has_qualified_execution_amount":bool(qualified and actionable),
        "trade_authorized":False,
        "asset": target,
        "verdict": public,
        **research_receipt(asset_result.get("input_health", {})),
        # 给用户看这个，不是 verdict.confidence（CIO 自报，只留档）——D10 P1
        "confidence_lookup": confidence_display(verdict, load_confidence_lookup(), with_raw=False),
        "cio_memo": cio_memo,
        "transcript_path": str(transcript_path) if transcript_path else "",
        "next_step": next_step,
        # 有角色没产出、CIO 被强制 HOLD：照给，但要让 agent 看见并转告用户
        **({"degraded": failure} if failure else {}),
    })


def cmd_save_committee(args: argparse.Namespace) -> None:
    """读 stdin 上来的 transcript，落到 memory/.committee/<date>/<asset>.md

    解析/落盘在 core/committee_runner.py:save_committee_transcript（与
    POST /api/committee/save 共享）
    """
    raw = sys.stdin.read()
    if not raw.strip():
        _print_json({"status": "error", "error": "empty stdin"})
        sys.exit(1)
    from openinvest.core.committee_runner import save_committee_transcript
    provider = getattr(args, "provider", None) or "claude"
    model = getattr(args, "model", None) or ""
    review_file=getattr(args,"reasoning_review_file",None)
    review_json=Path(review_file).read_text(encoding="utf-8") if review_file else None
    try:
        response = save_committee_transcript(args.symbol, raw, provider=provider, model=model,
                                            context_id=getattr(args, "context_id", ""),reasoning_review_json=review_json)
        from openinvest.core.holder_direction import public_verdict
        if isinstance(response.get('verdict'),dict):
            response={**response,'verdict':public_verdict(response['verdict'],current=response.get('current_direction_valid',True))}
        _print_json(response)
    except ValueError as e:   # CIO 解析不出裁决：不存档，退出码 1 让 agent 看见并重交
        _print_json({"status": "error", "error": str(e)})
        sys.exit(1)
