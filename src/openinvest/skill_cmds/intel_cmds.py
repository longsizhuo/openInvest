"""CLI subcommands for the knowledge base, radar, and supply-chain discovery."""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict

from openinvest.core.config import load_config
from openinvest.services.kb_export import (
    export_kb,
    ingest_note,
    kb_root,
    lint_kb,
    search_kb,
    sync_qmd_index,
)
from openinvest.services.radar_adapter import _discover_db_files, build_radar_brief
from openinvest.skill_cmds._helpers import _print_json
from openinvest.utils.advisory import is_advisory_mode

__all__ = ["cmd_kb", "cmd_radar", "cmd_discover_supply_chain", "cmd_import_form4", "cmd_discovery_radar",
           "cmd_scan_form4", "cmd_backfill_form4", "cmd_backtest_form4"]


def _fail(msg: str) -> None:
    _print_json({"status": "error", "error": msg})
    sys.exit(1)


def cmd_kb(args: argparse.Namespace) -> None:
    """Compile, sync, search, ingest, or lint the OKF Knowledge Base Wiki (`memory/kb/`)."""
    action = getattr(args, "kb_action", None)
    try:
        if action == "export":
            if is_advisory_mode():
                _fail("kb export is blocked in advisory mode (INVEST_ADVISORY_MODE=1)")
            res = export_kb(include_unverified=bool(getattr(args, "include_unverified", False)))
            _print_json(res)
            return

        if action == "sync":
            res = sync_qmd_index(embed=bool(getattr(args, "embed", False)))
            _print_json(res)
            return

        if action == "search":
            hits = search_kb(
                args.query,
                symbols=tuple(getattr(args, "symbols", None) or ()),
                role=getattr(args, "role", None),
                top_k=getattr(args, "top_k", None),
                use_qmd=not bool(getattr(args, "no_qmd", False)),
            )
            _print_json({"status": "ok", "count": len(hits), "hits": hits})
            return

        if action == "ingest":
            if is_advisory_mode():
                _fail("kb ingest is blocked in advisory mode (INVEST_ADVISORY_MODE=1)")
            file_arg = getattr(args, "file", None)
            content = getattr(args, "content", None)
            if file_arg:
                content = Path(file_arg).read_text(encoding="utf-8")
            if not content or not str(content).strip():
                raise ValueError("must provide --content or readable --file")
            res = ingest_note(
                args.title,
                str(content),
                doc_type=getattr(args, "doc_type", "kb-report"),
                symbols=tuple(getattr(args, "symbols", None) or ()),
                tags=tuple(getattr(args, "tags", None) or ()),
                visibility=getattr(args, "visibility", "public_asset"),
                published_at=getattr(args, "published_at", None),
                source_url=getattr(args, "source_url", None) or "",
            )
            _print_json(res)
            return

        if action == "lint":
            _print_json(lint_kb())
            return

        raise ValueError(f"unknown kb action: {action!r}")
    except (ValueError, OSError) as exc:
        _fail(str(exc))


def cmd_radar(args: argparse.Namespace) -> None:
    """Query read-only TrendRadar briefs or inspect local radar/qmd status."""
    action = getattr(args, "radar_action", None)
    try:
        if action == "brief":
            symbols = getattr(args, "symbols", None) or None
            res: Dict[str, Any] = build_radar_brief(
                symbols=symbols,
                role=getattr(args, "role", None),
                include_private_scoring=not bool(getattr(args, "public_only", False)),
                window_hours=getattr(args, "window_hours", None),
                top_k=getattr(args, "top_k", None),
                trendradar_path=getattr(args, "trendradar_path", None),
            )
            _print_json(res)
            return

        if action == "status":
            cfg = load_config().intel
            tr_raw = str(cfg.trendradar_path or "").strip()
            tr_exists = bool(tr_raw and Path(tr_raw).expanduser().exists())
            db_files = _discover_db_files(tr_raw) if tr_raw else []
            kb_dir = kb_root()
            cal_path = kb_dir / "calendar.yml"
            qmd_exe = shutil.which(cfg.qmd_bin)
            _print_json({
                "status": "ok",
                "intel": {
                    "mode": cfg.mode,
                    "trendradar_path": tr_raw,
                    "trendradar_exists": tr_exists,
                    "trendradar_db_count": len(db_files),
                    "qmd_bin": cfg.qmd_bin,
                    "qmd_available": bool(qmd_exe),
                    "qmd_path": qmd_exe,
                    "qmd_collection": cfg.qmd_collection,
                    "backtest_max_cutoff": cfg.backtest_max_cutoff,
                    "kb_root": str(kb_dir),
                    "calendar_exists": cal_path.exists(),
                },
            })
            return

        raise ValueError(f"unknown radar action: {action!r}")
    except (ValueError, OSError) as exc:
        _fail(str(exc))


def cmd_discover_supply_chain(args: argparse.Namespace) -> None:
    """Return the same discovery result as the local MCP tool."""
    if is_advisory_mode():
        _fail("discover-supply-chain is blocked in advisory mode (INVEST_ADVISORY_MODE=1)")
    from openinvest.services.supply_chain_discovery import discover_supply_chain

    try:
        result = discover_supply_chain(args.theme, exclude_watchlist=args.exclude_watchlist,
                                       max_candidates=args.max_candidates, as_of=args.as_of)
    except sqlite3.DatabaseError:
        _fail("Could not read the local database for supply-chain discovery.")
    _print_json(result)
    if result["status"] == "error":
        sys.exit(1)


def cmd_import_form4(args: argparse.Namespace) -> None:
    """文件只允许由本机用户显式指定，不给 MCP 暴露任意路径读取能力。"""
    if is_advisory_mode():
        _fail("import-form4 is blocked in advisory mode")
    from openinvest.services.discovery_radar import import_edgar_form4, import_form4

    try:
        if args.file is not None:
            if args.filed_at is not None:
                _fail("JSONL 须逐条提供 filed_at，不能用命令行参数覆盖")
            _print_json(import_form4(Path(args.file)))
        else:
            _print_json(import_edgar_form4(
                args.filed_at, path=Path(args.edgar) if args.edgar else None,
                from_sec=tuple(args.from_sec) if args.from_sec else None,
            ))
    except ValueError as exc:
        _fail(str(exc))
    except (OSError, sqlite3.Error):
        _fail("无法读取申报文件或写入发现数据库。")


def cmd_scan_form4(args: argparse.Namespace) -> None:
    """同一天重复运行会跳过已处理的编号。文件读取和联网功能仅在本地 CLI 提供。"""
    if is_advisory_mode():
        _fail("scan-form4 is blocked in advisory mode")
    from openinvest.services.form4_market import MIN_CAP, MAX_CAP
    from openinvest.services.form4_scan import scan_form4

    try:
        result = scan_form4(
            args.day, index=Path(args.index) if args.index is not None else None,
            index_archive=Path(args.index_archive) if args.index_archive is not None else None,
            filings_dir=Path(args.filings_dir) if args.filings_dir is not None else None,
            filed_times=Path(args.filed_times) if args.filed_times is not None else None,
            limit=args.limit, caps=Path(args.caps) if args.caps is not None else None,
            refresh_caps=args.refresh_caps, as_of=args.as_of,
            min_cap_usd=MIN_CAP if args.min_cap_usd is None else args.min_cap_usd,
            max_cap_usd=MAX_CAP if args.max_cap_usd is None else args.max_cap_usd,
        )
    except ValueError as exc:
        _fail(str(exc))
    except (OSError, sqlite3.Error):
        _fail("无法读取日索引、申报、市值文件或本地数据库，请核对权限和路径后重跑")
    _print_json(result)
    if result["status"] == "partial":
        sys.exit(2)


def cmd_backfill_form4(args: argparse.Namespace) -> None:
    """仅由本机明确传入文件路径，不在远程或咨询模式中读取。"""
    if is_advisory_mode():
        _fail("backfill-form4 is blocked in advisory mode")
    from openinvest.services.form4_history import backfill_form4

    try:
        report = backfill_form4(
            [Path(name) for name in args.quarters], date.fromisoformat(args.start), date.fromisoformat(args.end),
            index_dir=Path(args.index_dir) if args.index_dir else None,
            filed_times=Path(args.filed_times) if args.filed_times else None,
            filings_dir=Path(args.filings_dir) if args.filings_dir else None,
            plan_originals=args.plan_originals,
        )
        _print_json(report)
        if report["status"] == "partial":
            sys.exit(2)
    except ValueError as exc:
        _fail(str(exc))
    except (OSError, sqlite3.Error):
        _fail("无法读取季度文件、时间依据或写入本地数据库")


def cmd_backtest_form4(args: argparse.Namespace) -> None:
    """历史回放不读取账本，不请求当前市值。"""
    if is_advisory_mode():
        _fail("backtest-form4 is blocked in advisory mode")
    from openinvest.services.form4_backtest import backtest_form4
    from openinvest.services.form4_market import MIN_CAP, MAX_CAP

    try:
        if args.all_caps and (args.min_cap_usd is not None or args.max_cap_usd is not None):
            _fail("不筛选市值时不能指定上下限")
        report = backtest_form4(
            date.fromisoformat(args.start), date.fromisoformat(args.end), date.fromisoformat(args.as_of),
            sessions=Path(args.sessions), prices=Path(args.prices), benchmark=args.benchmark,
            caps=Path(args.caps) if args.caps else None, all_caps=args.all_caps,
            min_cap_usd=MIN_CAP if args.min_cap_usd is None else args.min_cap_usd,
            max_cap_usd=MAX_CAP if args.max_cap_usd is None else args.max_cap_usd,
            allow_index_times=args.allow_index_times, details=args.details,
            min_score=args.min_score, window_days=args.window_days,
            amendment_quarters=[Path(p) for p in args.amendment_quarters] if args.amendment_quarters else None,
            common_stock_originals=Path(args.common_stock_originals) if args.common_stock_originals is not None else None,
            index_dir=Path(args.index_dir) if args.index_dir else None,
        )
        _print_json(report)
        if report["status"] == "partial":
            sys.exit(2)
    except ValueError as exc:
        _fail(str(exc))
    except (OSError, sqlite3.Error):
        _fail("无法读取行情、交易日历、市值文件或历史申报库")


def cmd_discovery_radar(args: argparse.Namespace) -> None:
    """与本地 MCP 共用回放和查询逻辑。"""
    if is_advisory_mode():
        _fail("discovery-radar is blocked in advisory mode")
    from openinvest.services.discovery_radar import get_discovery_radar

    try:
        _print_json(get_discovery_radar(args.signal_types, args.min_score, as_of=args.as_of,
                                         window_days=args.window_days, min_cap_usd=args.min_cap_usd,
                                         max_cap_usd=args.max_cap_usd))
    except ValueError as exc:
        _fail(str(exc))
    except (OSError, sqlite3.Error):
        _fail("无法读取发现数据库。")
