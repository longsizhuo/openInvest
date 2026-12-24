"""Read-only TrendRadar SQLite adapter, calendar loader, and private cross-scoring."""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

import yaml

from openinvest.calc.intel_radar import (
    VALID_ROLES,
    dedup_and_cluster_items,
    effective_visible_at,
    filter_for_role,
    is_visible_as_of,
    parse_timestamp_utc,
    score_private_relevance,
)
from openinvest.core.config import load_config
from openinvest.core.memory_store import MemoryStore
from openinvest.services.symbol_map import canonical_symbols_for_entities, news_symbols_for
from openinvest.utils.advisory import is_advisory_mode
from openinvest.utils.read_only import ReadOnlyWalUnavailable, connect_sqlite_reader

log = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))
_DB_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_HHMM_RE = re.compile(r"^(\d{1,2}:\d{2})(?::(\d{2}))?$")

_BUILTIN_ALIASES: Dict[str, tuple[str, ...]] = {
    "GC=F": ("gold", "xau", "bullion", "黄金", "金价"),
    "510300.SS": ("csi 300", "csi300", "沪深300", "沪深 300", "a股", "上证"),
    "NDQ.AX": ("nasdaq", "nasdaq 100", "ndq", "纳指", "纳斯达克"),
    "^NDX": ("nasdaq", "nasdaq 100", "ndx", "纳指", "纳斯达克"),
    "BTC-USD": ("bitcoin", "btc", "比特币"),
    "ETH-USD": ("ethereum", "eth", "以太坊"),
}
_MACRO_TERMS = (
    "fed", "fomc", "cpi", "ppi", "pce", "non-farm", "payroll", "inflation",
    "rate cut", "rate hike", "interest rate", "treasury", "pboc", "tariff",
    "美联储", "降息", "加息", "通胀", "央行", "关税", "非农", "国债",
)
_RISK_TERMS = (
    "crash", "plunge", "slump", "selloff", "sell-off", "miss", "downgrade",
    "ban", "sanction", "war", "default", "warning", "surge in vix", "hike",
    "暴跌", "大跌", "跳水", "下调", "制裁", "违约", "加息", "风险", "预警",
)
_OPP_TERMS = (
    "beat", "upgrade", "rally", "surge", "rate cut", "dovish", "stimulus",
    "buyback", "guidance raise", "大涨", "上调", "降息", "宽松", "回购", "超预期",
)


def _discover_db_files(trendradar_path: str | Path) -> List[Path]:
    raw = str(trendradar_path or "").strip()
    if not raw:
        return []
    root = Path(raw).expanduser()
    if not root.exists():
        return []
    if root.is_file():
        return [root] if root.suffix in {".db", ".sqlite", ".sqlite3"} else []

    candidates: List[Path] = []
    for sub in ("output/news", "output/rss", "news", "rss", ""):
        base = root / sub if sub else root
        if base.is_dir():
            for p in sorted(base.glob("*.db")):
                if p not in candidates:
                    candidates.append(p)
            for p in sorted(base.glob("*.sqlite")):
                if p not in candidates:
                    candidates.append(p)
    return candidates


def _parse_tr_time(raw: Any, *, db_date: Optional[str]) -> Optional[datetime]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = _HHMM_RE.fullmatch(text)
    if m and db_date:
        sec = m.group(2) or "00"
        text = f"{db_date} {m.group(1).zfill(5)}:{sec}"
    return parse_timestamp_utc(text, default_tz=_CST)


def _infer_symbols_and_category(title: str, snippet: str, known_symbols: Sequence[str]) -> tuple[List[str], List[str], str]:
    hay = f"{title} {snippet}".lower()
    entities: List[str] = [term for term in _MACRO_TERMS if term in hay]
    symbols: List[str] = list(canonical_symbols_for_entities([title.lower(), snippet.lower(), *entities]))

    for sym in known_symbols:
        s_clean = str(sym).strip()
        if not s_clean:
            continue
        aliases = set(_BUILTIN_ALIASES.get(s_clean.upper(), ()))
        for ref in news_symbols_for(s_clean):
            aliases.update(_BUILTIN_ALIASES.get(ref.upper(), ()))
        root = s_clean.split(".")[0].split("=")[0].lower()
        if len(root) >= 2:
            aliases.add(root)
        aliases.add(s_clean.lower())
        for al in aliases:
            if len(al) <= 3 and al.isascii():
                if re.search(rf"\b{re.escape(al)}\b", hay) and s_clean not in symbols:
                    symbols.append(s_clean)
                    break
            elif al in hay and s_clean not in symbols:
                symbols.append(s_clean)
                break

    category = "macro" if entities else "market"
    return list(dict.fromkeys(symbols)), list(dict.fromkeys(entities)), category


def _heuristic_stance(title: str, snippet: str) -> str:
    hay = f"{title} {snippet}".lower()
    has_risk = any(t in hay for t in _RISK_TERMS)
    has_opp = any(t in hay for t in _OPP_TERMS)
    if has_risk and not has_opp:
        return "risk"
    if has_opp and not has_risk:
        return "opportunity"
    return "neutral"


def _read_single_db(
    db_path: Path,
    *,
    anchor: datetime,
    window_start: datetime,
    backtest_cutoff: Optional[str],
    known_symbols: Sequence[str],
    strict_snapshot: bool,
) -> List[Dict[str, Any]]:
    date_m = _DB_DATE_RE.search(db_path.stem)
    db_date = date_m.group(1) if date_m else None
    items: List[Dict[str, Any]] = []

    try:
        conn = connect_sqlite_reader(db_path, check_same_thread=False, timeout=5.0)
    except (OSError, sqlite3.Error, ReadOnlyWalUnavailable) as exc:
        if strict_snapshot:
            raise
        log.warning("TrendRadar DB unreadable (%s): %s", db_path, exc)
        return []

    try:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "news_items" in tables:
            has_platforms = "platforms" in tables
            sql = (
                "SELECT n.*, p.name AS platform_name FROM news_items n "
                "LEFT JOIN platforms p ON n.platform_id = p.id"
                if has_platforms
                else "SELECT *, platform_id AS platform_name FROM news_items"
            )
            for row in conn.execute(sql).fetchall():
                keys = set(row.keys())
                title = str(row["title"] or "").strip()
                if not title:
                    continue
                first_dt = _parse_tr_time(row["first_crawl_time"] if "first_crawl_time" in keys else None, db_date=db_date)
                last_dt = _parse_tr_time(row["last_crawl_time"] if "last_crawl_time" in keys else None, db_date=db_date)
                if strict_snapshot and (last_dt is None or last_dt > anchor):
                    continue
                last_dt = last_dt or first_dt
                vis_dt = effective_visible_at(None, first_dt)
                if not is_visible_as_of(vis_dt, anchor, max_cutoff=backtest_cutoff):
                    continue
                if vis_dt < window_start:
                    continue
                if last_dt and last_dt > anchor:
                    last_dt = anchor
                plat = str((row["platform_name"] if "platform_name" in keys else None) or row["platform_id"] or "trendradar")
                syms, ents, cat = _infer_symbols_and_category(title, "", known_symbols)
                items.append({
                    "title": title,
                    "snippet": "",
                    "url": str((row["url"] if "url" in keys else "") or ""),
                    "source": f"trendradar:{plat}",
                    "kind": "news",
                    "category": cat,
                    "stance": _heuristic_stance(title, ""),
                    "rank": row["rank"] if "rank" in keys else None,
                    "crawl_count": row["crawl_count"] if "crawl_count" in keys else 1,
                    "symbols": syms,
                    "entities": ents,
                    "acquired_at": first_dt.isoformat() if first_dt else None,
                    "first_seen_at": first_dt.isoformat() if first_dt else None,
                    "last_seen_at": last_dt.isoformat() if last_dt else None,
                    "visible_at": vis_dt.isoformat() if vis_dt else None,
                })

        if "rss_items" in tables:
            has_feeds = "rss_feeds" in tables
            sql = (
                "SELECT i.*, f.name AS feed_name FROM rss_items i "
                "LEFT JOIN rss_feeds f ON i.feed_id = f.id"
                if has_feeds
                else "SELECT *, feed_id AS feed_name FROM rss_items"
            )
            for row in conn.execute(sql).fetchall():
                keys = set(row.keys())
                title = str(row["title"] or "").strip()
                if not title:
                    continue
                snippet = str((row["summary"] if "summary" in keys else "") or "").strip()[:260]
                first_dt = _parse_tr_time(row["first_crawl_time"] if "first_crawl_time" in keys else None, db_date=db_date)
                last_dt = _parse_tr_time(row["last_crawl_time"] if "last_crawl_time" in keys else None, db_date=db_date)
                if strict_snapshot and (last_dt is None or last_dt > anchor):
                    continue
                last_dt = last_dt or first_dt
                pub_dt = _parse_tr_time(row["published_at"] if "published_at" in keys else None, db_date=db_date)
                vis_dt = effective_visible_at(pub_dt, first_dt)
                if not is_visible_as_of(vis_dt, anchor, max_cutoff=backtest_cutoff):
                    continue
                if vis_dt < window_start:
                    continue
                if last_dt and last_dt > anchor:
                    last_dt = anchor
                feed = str((row["feed_name"] if "feed_name" in keys else None) or row["feed_id"] or "rss")
                syms, ents, cat = _infer_symbols_and_category(title, snippet, known_symbols)
                items.append({
                    "title": title,
                    "snippet": snippet,
                    "url": str((row["url"] if "url" in keys else "") or ""),
                    "source": f"rss:{feed}",
                    "kind": "news",
                    "category": cat,
                    "stance": _heuristic_stance(title, snippet),
                    "rank": None,
                    "crawl_count": row["crawl_count"] if "crawl_count" in keys else 1,
                    "symbols": syms,
                    "entities": ents,
                    "published_at": pub_dt.isoformat() if pub_dt else None,
                    "acquired_at": first_dt.isoformat() if first_dt else None,
                    "first_seen_at": first_dt.isoformat() if first_dt else None,
                    "last_seen_at": last_dt.isoformat() if last_dt else None,
                    "visible_at": vis_dt.isoformat() if vis_dt else None,
                })
    finally:
        conn.close()

    return items


def load_trendradar_items(
    trendradar_path: str | Path,
    *,
    window_hours: int = 72,
    as_of: Optional[datetime] = None,
    backtest_cutoff: Optional[str] = None,
    known_symbols: Sequence[str] = (),
    strict_snapshot: bool = False,
) -> List[Dict[str, Any]]:
    """Load TrendRadar items. Strict snapshots require a cutoff-visible last crawl."""
    if as_of is not None and as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    anchor = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_start = anchor - timedelta(hours=window_hours)

    out: List[Dict[str, Any]] = []
    for db_file in _discover_db_files(trendradar_path):
        out.extend(
            _read_single_db(
                db_file,
                anchor=anchor,
                window_start=window_start,
                backtest_cutoff=backtest_cutoff,
                known_symbols=known_symbols,
                strict_snapshot=strict_snapshot,
            )
        )
    return out


def _load_calendar_items(
    store: MemoryStore,
    *,
    anchor: datetime,
    backtest_cutoff: Optional[str],
) -> List[Dict[str, Any]]:
    cal_path = store.root / "kb" / "calendar.yml"
    if not cal_path.exists():
        return []
    try:
        data = yaml.safe_load(cal_path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return []

    rows = data.get("events", data) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []

    horizon_start = anchor - timedelta(hours=24)
    horizon_end = anchor + timedelta(days=7)
    out: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        acq_dt = parse_timestamp_utc(row.get("acquired_at"))
        if not is_visible_as_of(acq_dt, anchor, max_cutoff=backtest_cutoff):
            continue
        sched_dt = parse_timestamp_utc(row.get("scheduled_at"))
        if sched_dt is None or not (horizon_start <= sched_dt <= horizon_end):
            continue
        sym = str(row.get("symbol") or "").strip()
        out.append({
            "title": f"[CALENDAR {sched_dt.strftime('%Y-%m-%d')}] {row['title']}",
            "snippet": str(row.get("note") or ""),
            "url": str(row.get("url") or ""),
            "source": str(row.get("source") or "calendar"),
            "kind": "calendar",
            "category": "calendar",
            "stance": "neutral",
            "rank": 1 if int(row.get("importance") or 2) >= 3 else 10,
            "crawl_count": 1,
            "symbols": [sym] if sym else [],
            "entities": [str(row.get("kind") or "macro").lower()],
            "acquired_at": acq_dt.isoformat() if acq_dt else None,
            "first_seen_at": acq_dt.isoformat() if acq_dt else None,
            "last_seen_at": acq_dt.isoformat() if acq_dt else None,
            "visible_at": acq_dt.isoformat() if acq_dt else None,
        })
    return out


def _load_private_context(store: MemoryStore) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]], Dict[str, Set[str]]]:
    try:
        from openinvest.core.portfolio_manager import MemoryNotInitialized, PortfolioManager
        pm = PortfolioManager(store=store)
    except Exception:  # noqa: BLE001
        return [], [], {}, [], {}

    holdings = list(pm.holdings.all())
    strategy = dict(pm.strategy.metadata) if hasattr(pm.strategy, "metadata") else dict(pm.strategy)
    targets = list(strategy.get("target_assets") or [])
    alias_map: Dict[str, Set[str]] = {}
    for row in [*holdings, *targets]:
        sym = str(row.get("symbol") or "").strip()
        if sym:
            alias_map[sym.upper()] = {s.upper() for s in news_symbols_for(sym)}

    insights: List[Dict[str, Any]] = []
    insights_dir = store.root / "insights"
    if insights_dir.exists():
        for md in sorted(insights_dir.glob("*.md")):
            doc = store.read(f"insights/{md.stem}", purpose="advice")
            if doc is not None:
                insights.append({"asset": doc.get("asset"), "tags": doc.get("tags") or []})
    return holdings, targets, strategy, insights, alias_map


def build_radar_brief(
    *,
    symbols: Optional[Sequence[str]] = None,
    role: Optional[str] = None,
    as_of: Optional[datetime] = None,
    backtest_cutoff: Optional[str] = None,
    include_private_scoring: bool = True,
    store: Optional[MemoryStore] = None,
    trendradar_path: str | Path | None = None,
    window_hours: Optional[int] = None,
    top_k: Optional[int] = None,
) -> Dict[str, Any]:
    """Build clustered, lifecycle-scored, role-isolated hot-topic radar output."""
    if as_of is not None and as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if role is not None and role.lower() not in VALID_ROLES:
        raise ValueError(f"invalid role {role!r}")

    cfg = load_config().intel
    ms = store or MemoryStore()
    anchor = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    win_h = window_hours if window_hours is not None else cfg.radar_window_hours
    limit = top_k if top_k is not None else cfg.radar_top_k
    tr_path = trendradar_path if trendradar_path is not None else cfg.trendradar_path

    advisory = is_advisory_mode()
    holdings: List[Dict[str, Any]] = []
    targets: List[Dict[str, Any]] = []
    strategy: Dict[str, Any] = {}
    insights: List[Dict[str, Any]] = []
    alias_map: Dict[str, Set[str]] = {}
    if not advisory:
        holdings, targets, strategy, insights, alias_map = _load_private_context(ms)

    known = list(
        dict.fromkeys([
            *(str(s) for s in (symbols or ())),
            *(str(h.get("symbol")) for h in holdings if h.get("symbol")),
            *(str(a.get("symbol")) for a in targets if a.get("symbol")),
        ])
    )

    items = load_trendradar_items(
        tr_path,
        window_hours=win_h,
        as_of=anchor,
        backtest_cutoff=backtest_cutoff,
        known_symbols=known,
    )
    items.extend(_load_calendar_items(ms, anchor=anchor, backtest_cutoff=backtest_cutoff))

    topics = dedup_and_cluster_items(items, as_of=anchor, half_life_hours=cfg.radar_half_life_hours)

    if symbols:
        wanted_expanded: Set[str] = set()
        for s in symbols:
            wanted_expanded.update(x.upper() for x in news_symbols_for(str(s)))
            wanted_expanded.add(str(s).upper())
        topics = [
            t
            for t in topics
            if (set(x.upper() for x in t.get("symbols") or []) & wanted_expanded)
            or t.get("category") in {"macro", "calendar"}
        ]

    allow_private = (
        include_private_scoring
        and not advisory
        and (role is None or role.lower() not in {"macro", "quant"})
    )
    if allow_private and (holdings or targets):
        enriched: List[Dict[str, Any]] = []
        for t in topics:
            rel = score_private_relevance(
                t,
                holdings=holdings,
                target_assets=targets,
                strategy=strategy,
                insights=insights,
                symbol_aliases=alias_map,
            )
            enriched.append({
                **t,
                "private_score": rel["total_score"],
                "holding_score": rel["holding_score"],
                "strategy_score": rel["strategy_score"],
                "insight_score": rel["insight_score"],
                "matched_holdings": rel["matched_holdings"],
                "matched_targets": rel["matched_targets"],
                "rationale": rel["rationale"],
                "label_kind": rel["label_kind"],
            })
        enriched.sort(key=lambda t: (-float(t.get("private_score") or 0.0), -t["public_heat_score"], t["last_seen_at"]))
        topics = enriched

    if role is not None:
        primary_sym = symbols[0] if symbols and len(symbols) == 1 else None
        topics = filter_for_role(role, kb_docs=[], radar_topics=topics, target_symbol=primary_sym)["radar_topics"]

    topics = topics[:limit]
    return {
        "status": "ok",
        "source": "trendradar" if tr_path else "calendar_only",
        "as_of": anchor.isoformat(),
        "count": len(topics),
        "topics": topics,
    }


__all__ = [
    "build_radar_brief",
    "load_trendradar_items",
]
