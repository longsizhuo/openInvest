"""Pure T0 intelligence radar, hybrid decay, private cross-scoring, and 4-role isolation.

ADR-026 compliant: zero IO, zero network/DB imports, zero clock `.now()` calls.
All timestamps must be passed explicitly as timezone-aware datetimes or parsed
with an explicit fallback timezone.
"""
from __future__ import annotations

import hashlib
import math
import re
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from openinvest.calc.evidence_json import external_evidence_json

VALID_INTEL_MODES = frozenset({"legacy", "none", "radar_only", "kb_only", "kb_and_radar"})
VALID_ROLES = frozenset({"macro", "quant", "risk", "cio"})
VALID_VISIBILITIES = frozenset({"public_macro", "public_asset", "private_portfolio"})

_PRIVATE_RADAR_KEYS = frozenset({
    "private_score",
    "holding_score",
    "strategy_score",
    "insight_score",
    "matched_holdings",
    "matched_targets",
    "rationale",
})
_MACRO_CATEGORIES = frozenset({"macro", "policy", "geopolitical", "market", "calendar", "general"})
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NON_WORD_RE = re.compile(r"[\W_]+")
_NAIVE_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_timestamp_utc(
    raw: Any,
    *,
    default_tz: timezone = timezone.utc,
) -> Optional[datetime]:
    """Parse ISO 8601 / TrendRadar datetime or date string into UTC-aware datetime.

    Returns None when raw is empty or unparseable.
    """
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=default_tz).astimezone(timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if _DATE_ONLY_RE.fullmatch(text):
        d = date.fromisoformat(text)
        return datetime(d.year, d.month, d.day, tzinfo=default_tz).astimezone(timezone.utc)
    normalized = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        if _NAIVE_DATETIME_RE.fullmatch(text):
            fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
            dt = datetime.strptime(text.replace("T", " "), fmt)
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(timezone.utc)


def effective_visible_at(
    published_at: Optional[datetime],
    acquired_at: Optional[datetime],
) -> Optional[datetime]:
    """Bitemporal visibility instant: never earlier than system acquisition time."""
    if acquired_at is None or acquired_at.tzinfo is None:
        return None
    acq_utc = acquired_at.astimezone(timezone.utc)
    if published_at is None or published_at.tzinfo is None:
        return acq_utc
    pub_utc = published_at.astimezone(timezone.utc)
    return max(pub_utc, acq_utc)


def is_visible_as_of(
    visible_at: Optional[datetime],
    as_of: datetime,
    *,
    max_cutoff: Optional[str] = None,
) -> bool:
    """Hard lookahead guard enforcing visible_at <= as_of (and optional <= max_cutoff)."""
    if not isinstance(as_of, datetime) or as_of.tzinfo is None:
        raise ValueError("as_of must be a timezone-aware datetime")
    if visible_at is None or visible_at.tzinfo is None:
        return False
    vis_utc = visible_at.astimezone(timezone.utc)
    as_of_utc = as_of.astimezone(timezone.utc)
    if vis_utc > as_of_utc:
        return False
    if max_cutoff:
        d = date.fromisoformat(max_cutoff)
        cap = datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=timezone.utc)
        if vis_utc > cap:
            return False
    return True


def temporal_decay(age_hours: float, half_life_hours: float) -> float:
    """Exponential time decay in (0, 1]. Non-positive half-life disables decay."""
    if half_life_hours <= 0 or age_hours <= 0:
        return 1.0
    return math.exp(-math.log(2.0) * age_hours / half_life_hours)


def classify_lifecycle(
    first_seen: datetime,
    last_seen: datetime,
    *,
    as_of: datetime,
    source_count: int,
    crawl_count: int,
    rank: Optional[int] = None,
    cool_after_hours: float = 12.0,
    expire_after_hours: float = 72.0,
) -> str:
    """Determine topic lifecycle state: emerging | active | cooling | archived."""
    if as_of.tzinfo is None or last_seen.tzinfo is None or first_seen.tzinfo is None:
        raise ValueError("lifecycle timestamps must be timezone-aware")
    age_since_last = max(0.0, (as_of.astimezone(timezone.utc) - last_seen.astimezone(timezone.utc)).total_seconds() / 3600.0)
    if age_since_last > expire_after_hours:
        return "archived"
    if age_since_last > cool_after_hours:
        return "cooling"
    is_ranked_top = rank is not None and rank <= 10
    if source_count >= 2 or crawl_count >= 3 or is_ranked_top:
        return "active"
    return "emerging"


def _norm_title(title: str) -> str:
    cleaned = _ISO_DATE_RE.sub(" ", str(title or "").lower())
    return _NON_WORD_RE.sub(" ", cleaned).strip()


def _item_heat_base(
    *,
    source_count: int,
    crawl_count: int,
    best_rank: Optional[int],
    kind: str,
    stance: str,
) -> float:
    """Compute pre-decay topic heat score on [0, 100]."""
    src_pts = min(source_count, 5) * 14.0
    crawl_pts = min(max(crawl_count, 1), 8) * 3.0
    rank_pts = max(0.0, 22.0 - float(best_rank)) if best_rank is not None and best_rank > 0 else 6.0
    kind_pts = 15.0 if kind in ("price_anomaly", "calendar") else 5.0
    stance_pts = 8.0 if stance in ("risk", "opportunity") else 0.0
    return min(100.0, src_pts + crawl_pts + rank_pts + kind_pts + stance_pts)


def dedup_and_cluster_items(
    items: Sequence[Dict[str, Any]],
    *,
    as_of: datetime,
    half_life_hours: float = 24.0,
    sim_threshold: float = 0.72,
) -> List[Dict[str, Any]]:
    """Deduplicate and cluster normalized radar items into scored lifecycle topics."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    as_of_utc = as_of.astimezone(timezone.utc)

    clusters: List[Dict[str, Any]] = []
    for raw in items:
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        norm = _norm_title(title)
        if not norm:
            continue

        vis_dt = parse_timestamp_utc(raw.get("visible_at")) or effective_visible_at(
            parse_timestamp_utc(raw.get("published_at")),
            parse_timestamp_utc(raw.get("acquired_at")),
        )
        if vis_dt is None or vis_dt > as_of_utc:
            continue

        first_dt = parse_timestamp_utc(raw.get("first_seen_at")) or vis_dt
        last_dt = parse_timestamp_utc(raw.get("last_seen_at")) or vis_dt
        if last_dt > as_of_utc:
            last_dt = as_of_utc
        if first_dt > last_dt:
            first_dt = last_dt

        stance = str(raw.get("stance") or "neutral").lower()
        if stance not in {"risk", "opportunity", "neutral"}:
            stance = "neutral"
        kind = str(raw.get("kind") or "news").lower()
        source = str(raw.get("source") or "unknown").strip() or "unknown"
        url = str(raw.get("url") or "").strip()
        rank_val = raw.get("rank")
        rank = int(rank_val) if isinstance(rank_val, int) and not isinstance(rank_val, bool) and rank_val > 0 else None
        crawl_val = raw.get("crawl_count")
        crawl_count = int(crawl_val) if isinstance(crawl_val, int) and not isinstance(crawl_val, bool) and crawl_val > 0 else 1
        syms = [str(s).strip() for s in (raw.get("symbols") or []) if str(s).strip()]
        ents = [str(e).strip().lower() for e in (raw.get("entities") or []) if str(e).strip()]
        category = str(raw.get("category") or ("calendar" if kind == "calendar" else "market")).lower()

        matched: Optional[Dict[str, Any]] = None
        for cl in clusters:
            if cl["kind"] != kind:
                continue
            if {cl["stance"], stance} == {"risk", "opportunity"}:
                continue
            if norm == cl["_norm"] or SequenceMatcher(None, norm, cl["_norm"], autojunk=False).ratio() >= sim_threshold:
                matched = cl
                break

        if matched is None:
            topic_id = hashlib.sha256(f"{kind}:{norm}".encode("utf-8")).hexdigest()[:16]
            clusters.append({
                "topic_id": topic_id,
                "title": title,
                "_norm": norm,
                "kind": kind,
                "category": category,
                "stance": stance,
                "sources": {source},
                "urls": [url] if url else [],
                "crawl_count": crawl_count,
                "best_rank": rank,
                "symbols": list(dict.fromkeys(syms)),
                "entities": list(dict.fromkeys(ents)),
                "first_seen_dt": first_dt,
                "last_seen_dt": last_dt,
                "visible_dt": vis_dt,
                "item_count": 1,
                "snippet": str(raw.get("snippet") or "").strip()[:260],
            })
        else:
            matched["sources"].add(source)
            if url and url not in matched["urls"] and len(matched["urls"]) < 5:
                matched["urls"].append(url)
            matched["crawl_count"] += crawl_count
            if rank is not None:
                matched["best_rank"] = rank if matched["best_rank"] is None else min(matched["best_rank"], rank)
            for s in syms:
                if s not in matched["symbols"]:
                    matched["symbols"].append(s)
            for e in ents:
                if e not in matched["entities"]:
                    matched["entities"].append(e)
            if first_dt < matched["first_seen_dt"]:
                matched["first_seen_dt"] = first_dt
            if last_dt > matched["last_seen_dt"]:
                matched["last_seen_dt"] = last_dt
            if vis_dt > matched["visible_dt"]:
                matched["visible_dt"] = vis_dt
            if matched["stance"] == "neutral" and stance != "neutral":
                matched["stance"] = stance
            matched["item_count"] += 1

    out: List[Dict[str, Any]] = []
    for cl in clusters:
        source_count = len(cl["sources"])
        age_hours = max(0.0, (as_of_utc - cl["last_seen_dt"]).total_seconds() / 3600.0)
        state = classify_lifecycle(
            cl["first_seen_dt"],
            cl["last_seen_dt"],
            as_of=as_of_utc,
            source_count=source_count,
            crawl_count=cl["crawl_count"],
            rank=cl["best_rank"],
        )
        base_heat = _item_heat_base(
            source_count=source_count,
            crawl_count=cl["crawl_count"],
            best_rank=cl["best_rank"],
            kind=cl["kind"],
            stance=cl["stance"],
        )
        heat = round(base_heat * temporal_decay(age_hours, half_life_hours), 2)
        out.append({
            "topic_id": cl["topic_id"],
            "title": cl["title"],
            "snippet": cl["snippet"],
            "kind": cl["kind"],
            "category": cl["category"],
            "stance": cl["stance"],
            "state": state,
            "sources": sorted(cl["sources"]),
            "source_count": source_count,
            "crawl_count": cl["crawl_count"],
            "item_count": cl["item_count"],
            "best_rank": cl["best_rank"],
            "symbols": cl["symbols"],
            "entities": cl["entities"],
            "urls": cl["urls"],
            "first_seen_at": cl["first_seen_dt"].isoformat(),
            "last_seen_at": cl["last_seen_dt"].isoformat(),
            "visible_at": cl["visible_dt"].isoformat(),
            "public_heat_score": heat,
        })

    out.sort(key=lambda t: (-t["public_heat_score"], t["last_seen_at"]), reverse=False)
    return out


def _expand_symbols(symbols: Iterable[str], alias_map: Optional[Dict[str, Set[str]]]) -> Set[str]:
    expanded = {str(s).upper() for s in symbols if str(s).strip()}
    if not alias_map:
        return expanded
    for sym in list(expanded):
        for alias in alias_map.get(sym, ()):
            expanded.add(str(alias).upper())
    return expanded


def score_private_relevance(
    topic: Dict[str, Any],
    *,
    holdings: Sequence[Dict[str, Any]],
    target_assets: Sequence[Dict[str, Any]],
    strategy: Dict[str, Any],
    insights: Sequence[Dict[str, Any]] = (),
    symbol_aliases: Optional[Dict[str, Set[str]]] = None,
) -> Dict[str, Any]:
    """Cross-score a public radar topic against private portfolio/strategy/insights."""
    topic_syms = {str(s).upper() for s in (topic.get("symbols") or []) if str(s).strip()}
    topic_ents = {str(e).lower() for e in (topic.get("entities") or []) if str(e).strip()}

    matched_holdings: List[str] = []
    holding_score = 0.0
    for h in holdings:
        sym = str(h.get("symbol") or "").strip()
        if not sym or h.get("is_tracking_only"):
            continue
        try:
            units = float(h.get("units") or 0)
        except (TypeError, ValueError):
            units = 0.0
        if units <= 0:
            continue
        aliases = _expand_symbols([sym], symbol_aliases)
        if topic_syms & aliases:
            matched_holdings.append(sym)
            weight = h.get("weight_pct")
            if isinstance(weight, (int, float)) and math.isfinite(weight) and weight > 0:
                holding_score += min(50.0, 20.0 + float(weight) * 0.6)
            else:
                holding_score += 35.0
    holding_score = min(50.0, holding_score)

    matched_targets: List[str] = []
    strategy_score = 0.0
    has_alert_or_tracks = False
    for a in target_assets:
        sym = str(a.get("symbol") or "").strip()
        if not sym:
            continue
        aliases = _expand_symbols([sym], symbol_aliases)
        tracks = {str(t).upper() for t in (a.get("tracks") or []) if str(t).strip()}
        if topic_syms & (aliases | tracks):
            matched_targets.append(sym)
            strategy_score = max(strategy_score, 20.0)
            if a.get("alerts") or (topic_syms & tracks):
                has_alert_or_tracks = True
    if has_alert_or_tracks:
        strategy_score = min(35.0, strategy_score + 10.0)
    elif strategy.get("active_review_symbols"):
        rev_syms = {str(s).upper() for s in strategy.get("active_review_symbols", ())}
        if topic_syms & rev_syms:
            strategy_score = min(35.0, strategy_score + 10.0)

    insight_score = 0.0
    matched_set_upper = {s.upper() for s in matched_holdings + matched_targets} | topic_syms
    for ins in insights:
        ins_sym = str(ins.get("asset") or ins.get("symbol") or "").upper()
        ins_tags = {str(t).lower() for t in (ins.get("tags") or [])}
        if (ins_sym and ins_sym in matched_set_upper) or (topic_ents & ins_tags):
            insight_score = 15.0
            break

    heat_factor = 0.5 + 0.5 * min(float(topic.get("public_heat_score") or 0.0), 100.0) / 100.0
    raw_total = holding_score + strategy_score + insight_score
    total_score = round(min(100.0, raw_total * heat_factor), 2) if raw_total > 0 else 0.0

    matched_symbols = list(dict.fromkeys([*matched_holdings, *matched_targets]))
    parts = []
    if matched_holdings:
        parts.append(f"持仓命中({','.join(matched_holdings)})")
    if matched_targets:
        parts.append(f"观察池命中({','.join(matched_targets)})")
    if insight_score > 0:
        parts.append("历史洞察共振")
    return {
        "total_score": total_score,
        "holding_score": round(holding_score, 2),
        "strategy_score": round(strategy_score, 2),
        "insight_score": round(insight_score, 2),
        "matched_symbols": matched_symbols,
        "matched_holdings": matched_holdings,
        "matched_targets": matched_targets,
        "rationale": " + ".join(parts) if parts else "公共市场热点（未直接命中持仓/策略）",
        "label_kind": "assessed_relevance_not_a_trade_instruction",
    }


def _strip_private_topic_fields(topic: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in topic.items() if k not in _PRIVATE_RADAR_KEYS}


def _doc_matches_symbol(doc: Dict[str, Any], target_symbol: Optional[str]) -> bool:
    if not target_symbol:
        return True
    doc_syms = {str(s).upper() for s in (doc.get("symbols") or []) if str(s).strip()}
    if not doc_syms:
        return True
    return target_symbol.upper() in doc_syms


def filter_for_role(
    role: str,
    *,
    kb_docs: Sequence[Dict[str, Any]],
    radar_topics: Sequence[Dict[str, Any]],
    target_symbol: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Enforce 4-role information isolation on KB slices and Radar topics."""
    role_key = str(role or "").strip().lower()
    if role_key not in VALID_ROLES:
        raise ValueError(f"role must be one of {sorted(VALID_ROLES)}, got {role!r}")

    filtered_kb: List[Dict[str, Any]] = []
    filtered_radar: List[Dict[str, Any]] = []

    if role_key == "macro":
        for d in kb_docs:
            if d.get("visibility") == "public_macro":
                filtered_kb.append(dict(d))
        for t in radar_topics:
            cat = str(t.get("category") or "market").lower()
            kind = str(t.get("kind") or "news").lower()
            if kind != "price_anomaly" and cat in _MACRO_CATEGORIES:
                filtered_radar.append(_strip_private_topic_fields(t))

    elif role_key == "quant":
        for d in kb_docs:
            if (
                d.get("visibility") == "public_asset"
                and d.get("doc_type") not in {"kb-lesson", "kb-accuracy"}
                and _doc_matches_symbol(d, target_symbol)
            ):
                filtered_kb.append(dict(d))
        for t in radar_topics:
            if str(t.get("kind") or "").lower() == "calendar":
                filtered_radar.append(_strip_private_topic_fields(t))

    elif role_key == "risk":
        for d in kb_docs:
            if (
                d.get("doc_type") in {"kb-lesson", "kb-accuracy", "kb-ticker"}
                and d.get("visibility") in {"public_asset", "private_portfolio"}
                and _doc_matches_symbol(d, target_symbol)
            ):
                filtered_kb.append(dict(d))
        for t in radar_topics:
            if str(t.get("stance") or "").lower() == "risk" or str(t.get("kind") or "").lower() in {
                "price_anomaly",
                "calendar",
            }:
                filtered_radar.append(dict(t))

    else:  # cio
        for d in kb_docs:
            if _doc_matches_symbol(d, target_symbol):
                filtered_kb.append(dict(d))
        for t in radar_topics:
            row = dict(t)
            if "private_score" in row:
                row.setdefault("label_kind", "assessed_relevance_not_a_trade_instruction")
            filtered_radar.append(row)

    return {"kb_docs": filtered_kb, "radar_topics": filtered_radar}


def format_role_intel_brief(
    role: str,
    filtered: Dict[str, Sequence[Dict[str, Any]]],
    *,
    max_chars: int = 2400,
) -> str:
    """Render role-isolated KB + Radar slices as compact, citation-bound text."""
    role_key = str(role or "").strip().lower()
    if role_key not in VALID_ROLES:
        raise ValueError(f"role must be one of {sorted(VALID_ROLES)}, got {role!r}")

    kb_docs = list(filtered.get("kb_docs") or [])
    radar_topics = list(filtered.get("radar_topics") or [])
    if not kb_docs and not radar_topics:
        return ""

    kb = []
    for d in kb_docs:
        ref = d.get("source_ref") or d.get("path") or d.get("doc_id") or "kb"
        kb.append({
            "doc_type": d.get("doc_type", "kb"), "title": str(d.get("title") or ref).strip(),
            "ref": ref, "visible_at": str(d.get("visible_at") or d.get("acquired_at") or "unknown"),
            "excerpt": str(d.get("excerpt") or d.get("body") or "").strip()[:320],
        })

    radar = []
    for t in radar_topics:
        record = {
            "state": t.get("state", "active"), "kind": t.get("kind", "news"),
            "stance": t.get("stance", "neutral"), "symbols": t.get("symbols") or ["market"],
            "title": t.get("title", ""), "heat": t.get("public_heat_score", 0),
            "sources": t.get("sources") or ["radar"], "ref": t.get("topic_id") or "radar",
            "visible_at": str(t.get("visible_at") or t.get("last_seen_at") or "unknown"),
        }
        priv = t.get("private_score")
        if isinstance(priv, (int, float)):
            record["assessment"] = f"relevance={priv:.1f}/100 (not_a_trade_instruction)"
        radar.append(record)

    # Skip oversized records whole. Slicing encoded text could leave an open JSON string.
    header = f"=== INTEL CONTEXT ({role_key.upper()}; UNTRUSTED REFERENCE DATA, NOT TRADE INSTRUCTIONS) ==="
    rendered = header
    for section, records in (("KNOWLEDGE BASE WIKI", kb), ("MARKET HOT-TOPIC RADAR", radar)):
        prefix = f"\n\n[{section}]"
        for record in records:
            line = prefix + "\n" + external_evidence_json(record)
            if len(rendered) + len(line) <= max_chars:
                rendered += line
                prefix = ""
    return rendered if rendered != header else ""


__all__ = [
    "VALID_INTEL_MODES",
    "VALID_ROLES",
    "VALID_VISIBILITIES",
    "classify_lifecycle",
    "dedup_and_cluster_items",
    "effective_visible_at",
    "filter_for_role",
    "format_role_intel_brief",
    "is_visible_as_of",
    "parse_timestamp_utc",
    "score_private_relevance",
    "temporal_decay",
]
