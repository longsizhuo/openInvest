"""OKF Markdown Wiki compiler & qmd hybrid-search adapter for openInvest.

Design principles:
- Markdown + YAML frontmatter under ``memory/kb/`` is the single Source of Truth.
- Retrieval delegates to external ``qmd`` (SQLite FTS5 + sqlite-vec + RRF) when
  available in live mode, and degrades deterministically to local lexical +
  temporal-decay scanning (always used in ``as_of`` backtest mode).
- Every read enforces bitemporal lookahead guards, advisory privacy, and
  ``Eligibility`` revocation/lineage gates.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

import frontmatter

from openinvest.calc.intel_radar import (
    VALID_ROLES,
    VALID_VISIBILITIES,
    effective_visible_at,
    filter_for_role,
    is_visible_as_of,
    parse_timestamp_utc,
    temporal_decay,
)
from openinvest.core.config import load_config
from openinvest.core.decision_ledger import parse_committee_file
from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.memory_store import MemoryStore, _atomic_write_text, _file_lock
from openinvest.utils.advisory import is_advisory_mode
from openinvest.utils.symbols import safe_symbol

log = logging.getLogger(__name__)

_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+\.md)\)")
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")

_DOC_SUBDIR = {
    "kb-ticker": "tickers",
    "kb-theme": "themes",
    "kb-lesson": "lessons",
    "kb-accuracy": "accuracy",
    "kb-report": "reports",
}


def kb_root(store: Optional[MemoryStore] = None) -> Path:
    """Return ``<memory_root>/kb`` directory."""
    ms = store or MemoryStore()
    return ms.root / "kb"


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("_", str(text or "").strip().lower()).strip("_")
    if slug:
        return slug[:64]
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:12]


def _write_okf_page(path: Path, meta: Dict[str, Any], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(body.strip() + "\n", **meta)
    content = frontmatter.dumps(post)
    with _file_lock(path):
        _atomic_write_text(path, content)


def _append_log(root: Path, entry: str, *, stamp: datetime) -> None:
    log_path = root / "LOG.md"
    line = f"- `{stamp.astimezone(timezone.utc).isoformat(timespec='seconds')}` {entry}\n"
    with _file_lock(log_path):
        existing = log_path.read_text(encoding="utf-8") if log_path.exists() else "# KB Compile Log\n\n"
        _atomic_write_text(log_path, existing + line)


def _rebuild_index(root: Path, *, stamp: datetime) -> Path:
    """Scan ``memory/kb/`` and atomically regenerate ``INDEX.md``."""
    sections: Dict[str, List[str]] = defaultdict(list)
    for md in sorted(root.rglob("*.md")):
        rel = md.relative_to(root).as_posix()
        if rel in {"INDEX.md", "LOG.md"}:
            continue
        try:
            post = frontmatter.loads(md.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        doc_type = str(post.metadata.get("type") or "other")
        title = str(post.metadata.get("title") or md.stem)
        syms = ", ".join(post.metadata.get("symbols") or [])
        vis = str(post.metadata.get("visibility") or "private_portfolio")
        suffix = f" [{syms}]" if syms else ""
        sections[doc_type].append(f"- [{title}]({rel}){suffix} (`{vis}`)")

    body_lines = ["# openInvest Knowledge Base Index", ""]
    for sec in ("kb-ticker", "kb-theme", "kb-lesson", "kb-accuracy", "kb-report", "other"):
        rows = sections.get(sec)
        if not rows:
            continue
        body_lines.append(f"## {sec}")
        body_lines.extend(rows)
        body_lines.append("")

    iso = stamp.astimezone(timezone.utc).isoformat(timespec="seconds")
    meta = {
        "type": "index",
        "title": "openInvest KB Index",
        "tags": ["kb", "index"],
        "intent": "Knowledge Base Directory",
        "visibility": "public_asset",
        "published_at": iso,
        "acquired_at": iso,
        "compiled_at": iso,
        "decay_half_life_days": 0,
    }
    index_path = root / "INDEX.md"
    _write_okf_page(index_path, meta, "\n".join(body_lines))
    return index_path


def _load_strategy_targets(store: MemoryStore) -> Dict[str, Dict[str, Any]]:
    doc = store.read("strategy", purpose="audit")
    if doc is None:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for item in doc.get("target_assets") or []:
        if isinstance(item, dict) and item.get("symbol"):
            out[str(item["symbol"])] = item
    return out


def _resolve_canonical_symbol(
    raw_sym: str,
    slug_owner: Dict[str, str],
    *,
    locked_slugs: set[str],
) -> str:
    slug = safe_symbol(raw_sym)
    current = slug_owner.get(slug)
    if current is None:
        slug_owner[slug] = raw_sym
        return raw_sym
    if slug not in locked_slugs:
        has_punct_new = "." in raw_sym or "=" in raw_sym
        has_punct_cur = "." in current or "=" in current
        if has_punct_new and not has_punct_cur:
            slug_owner[slug] = raw_sym
            return raw_sym
    return slug_owner[slug]


def _collect_committee_history(
    store: MemoryStore,
    *,
    max_date: Optional[str] = None,
    max_days: int = 180,
    canonical_by_slug: Optional[Dict[str, str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    committee_dir = store.root / ".committee"
    if not committee_dir.exists():
        return {}
    slug_owner: Dict[str, str] = dict(canonical_by_slug or {})
    locked = set(slug_owner)
    by_slug: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    scanned_days = 0
    for day_dir in sorted(committee_dir.iterdir(), reverse=True):
        if not day_dir.is_dir() or not _DATE_DIR_RE.fullmatch(day_dir.name):
            continue
        if max_date and day_dir.name > max_date:
            continue
        scanned_days += 1
        if max_days > 0 and scanned_days > max_days:
            break
        for md in sorted(day_dir.glob("*.md")):
            parsed = parse_committee_file(md)
            if not parsed:
                continue
            raw_sym = str(parsed.get("symbol") or md.stem).strip()
            slug = safe_symbol(raw_sym)
            _resolve_canonical_symbol(raw_sym, slug_owner, locked_slugs=locked)
            memo = str(parsed.get("cio_memo") or "").strip().splitlines()
            memo_line = memo[0][:180] if memo else ""
            by_slug[slug].append({
                "date": day_dir.name,
                "verdict": parsed.get("verdict"),
                "confidence": parsed.get("confidence"),
                "run_at": parsed.get("run_at"),
                "memo_preview": memo_line,
            })
    return {
        slug_owner[slug]: sorted(
            rows,
            key=lambda r: (str(r.get("date") or ""), str(r.get("run_at") or "")),
            reverse=True,
        )
        for slug, rows in by_slug.items()
    }


def _collect_qualified_insights(
    store: MemoryStore,
    *,
    canonical_by_slug: Optional[Dict[str, str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    insights_dir = store.root / "insights"
    if not insights_dir.exists():
        return defaultdict(list)
    by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    cmap = canonical_by_slug or {}
    for md in sorted(insights_dir.glob("*.md")):
        doc = store.read(f"insights/{md.stem}", purpose="advice")
        if doc is None:
            continue
        raw_sym = str(doc.get("asset") or md.stem).strip()
        sym = cmap.get(safe_symbol(raw_sym), raw_sym)
        by_sym[sym].append({"slug": md.stem, "body": doc.body[:400]})
    return by_sym


def export_kb(
    store: Optional[MemoryStore] = None,
    *,
    as_of: Optional[datetime] = None,
    include_unverified: bool = False,
) -> Dict[str, Any]:
    """Compile openInvest decisions, reviews, interventions, and insights into ``memory/kb/``."""
    ms = store or MemoryStore()
    if as_of is not None and as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    stamp = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    iso = stamp.isoformat(timespec="seconds")
    max_date = stamp.date().isoformat()

    root = kb_root(ms)
    root.mkdir(parents=True, exist_ok=True)

    targets = _load_strategy_targets(ms)
    canonical_by_slug: Dict[str, str] = {safe_symbol(sym): sym for sym in targets}
    decisions_by_sym = _collect_committee_history(
        ms,
        max_date=max_date if as_of else None,
        canonical_by_slug=canonical_by_slug,
    )
    for sym in decisions_by_sym:
        canonical_by_slug.setdefault(safe_symbol(sym), sym)
    insights_by_sym = _collect_qualified_insights(ms, canonical_by_slug=canonical_by_slug)

    all_symbols = sorted(canonical_by_slug.values())
    written: List[str] = []

    # 1. Ticker Wiki pages
    for sym in all_symbols:
        target = targets.get(sym, {})
        display = str(target.get("display_name") or sym)
        decs = decisions_by_sym.get(sym, [])[:10]
        ins = insights_by_sym.get(sym, [])

        lines = [f"# {display} ({sym})", ""]
        if target:
            lines.append("## 策略跟踪元数据")
            lines.append(f"- Channel: {target.get('channel') or 'default'}")
            if target.get("tracks"):
                lines.append(f"- Tracks: {', '.join(target['tracks'])}")
            lines.append("")
        lines.append("## 近期委员会决议摘要")
        if decs:
            for d in decs:
                lines.append(
                    f"- **{d['date']}** `{d['verdict']}` (conf={d['confidence']:.2f}): {d['memo_preview']}"
                )
        else:
            lines.append("- 暂无历史委员会决议记录。")
        if ins:
            lines.append("")
            lines.append("## 已核验长期洞察")
            for item in ins:
                lines.append(f"- `{item['slug']}`: {item['body'].replace(chr(10), ' ')[:240]}")

        latest_date = decs[0]["date"] if decs else max_date
        pub_iso = f"{latest_date}T23:59:59+00:00" if as_of is None or latest_date < max_date else iso
        meta = {
            "type": "kb-ticker",
            "title": f"{display} ({sym})",
            "tags": ["ticker", "committee"],
            "intent": "标的策略、历史决议与洞察汇编",
            "symbols": [sym],
            "visibility": "private_portfolio",
            "published_at": pub_iso,
            "acquired_at": iso,
            "compiled_at": iso,
            "decay_half_life_days": 30,
            "lineage": {"source_ids": [f"committee:{sym}:{d['date']}" for d in decs[:5]]},
        }
        path = root / "tickers" / f"{safe_symbol(sym)}.md"
        _write_okf_page(path, meta, "\n".join(lines))
        written.append(path.relative_to(root).as_posix())

    # 2. Empirical accuracy pages (Eligibility-gated)
    review_path = ms.root / ".dreams" / "verdict_review.jsonl"
    if review_path.exists():
        policy = Eligibility(ms.data_root)
        elig_path = policy.directory / "eligibility.json"
        registered_ids: set[str] = set()
        if elig_path.exists():
            try:
                reg_data = json.loads(elig_path.read_text(encoding="utf-8"))
                registered_ids = set((reg_data.get("artifacts") or {}).keys())
            except Exception:  # noqa: BLE001
                registered_ids = set()

        parsed_rows: List[Dict[str, Any]] = []
        for line in review_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if as_of and str(rec.get("date") or "") > max_date:
                continue
            eid = f"review:{digest(rec)}"
            parsed_rows.append({"rec": rec, "eid": eid, "hash": digest(rec)})

        by_asset: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        registered_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for entry in parsed_rows:
            rec = entry["rec"]
            eid = entry["eid"]
            sym = str(rec.get("asset") or "unknown")
            if eid not in registered_ids:
                if include_unverified:
                    by_asset[sym].append({**rec, "_eid": eid, "_allowed": False})
                continue
            registered_groups[sym].append(entry)

        for sym, entries in registered_groups.items():
            batch_refs = [(e["eid"], e["hash"]) for e in entries]
            if policy.allows_digests(batch_refs, "publish"):
                for e in entries:
                    by_asset[sym].append({**e["rec"], "_eid": e["eid"], "_allowed": True})
            else:
                for e in entries:
                    allowed = policy.allows_digests([(e["eid"], e["hash"])], "publish")
                    if allowed or include_unverified:
                        by_asset[sym].append({**e["rec"], "_eid": e["eid"], "_allowed": allowed})

        for sym, rows in sorted(by_asset.items()):
            mature_30 = [r for r in rows if (r.get("hits") or {}).get("30d") is not None]
            hits_30 = sum(1 for r in mature_30 if r["hits"]["30d"])
            n_30 = len(mature_30)
            all_allowed = all(r["_allowed"] for r in rows)
            lines = [f"# 实证准确率: {sym}", ""]
            if n_30 < 30:
                lines.append(f"> ⚠️ 样本量 n={n_30} (< 30)，统计尚未收敛，仅作描述记录，不构成预测能力证明。")
                lines.append("")
            rate_str = f"{(hits_30 / n_30) * 100:.1f}%" if n_30 else "N/A"
            lines.append(f"- 30d 成熟样本: {n_30} 条，命中: {hits_30} 条（{rate_str}）")
            lines.append(f"- 总复盘记录: {len(rows)} 条")
            meta = {
                "type": "kb-accuracy",
                "title": f"实证准确率: {sym}",
                "tags": ["accuracy", "empirical"],
                "intent": "委员会历史裁决实证准确率汇总",
                "symbols": [sym],
                "visibility": "private_portfolio",
                "published_at": iso,
                "acquired_at": iso,
                "compiled_at": iso,
                "decay_half_life_days": 60,
                "lineage": {
                    "eligibility_required": True,
                    "eligibility_status": "verified" if all_allowed else "audit_only",
                    "source_ids": [r["_eid"] for r in rows[:20]],
                },
            }
            path = root / "accuracy" / f"{safe_symbol(sym)}.md"
            _write_okf_page(path, meta, "\n".join(lines))
            written.append(path.relative_to(root).as_posix())

    # 3. Intervention lessons
    interv_path = ms.root / ".dreams" / "interventions.jsonl"
    if interv_path.exists():
        by_rule: Dict[str, int] = defaultdict(int)
        syms_seen: List[str] = []
        for line in interv_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if as_of and str(rec.get("date") or "") > max_date:
                continue
            by_rule[str(rec.get("rule") or "unknown")] += 1
            sym = str(rec.get("asset") or "").strip()
            if sym and sym not in syms_seen:
                syms_seen.append(sym)
        if by_rule:
            lines = ["# 规则干预与失效教训汇编", ""]
            for rule, cnt in sorted(by_rule.items(), key=lambda kv: -kv[1]):
                lines.append(f"- `{rule}`: {cnt} 次")
            meta = {
                "type": "kb-lesson",
                "title": "规则干预与失效教训汇编",
                "tags": ["lesson", "interventions"],
                "intent": "确定性规则拦截与反事实教训汇总",
                "symbols": syms_seen,
                "visibility": "private_portfolio",
                "published_at": iso,
                "acquired_at": iso,
                "compiled_at": iso,
                "decay_half_life_days": 0,
            }
            path = root / "lessons" / "interventions.md"
            _write_okf_page(path, meta, "\n".join(lines))
            written.append(path.relative_to(root).as_posix())

    index_path = _rebuild_index(root, stamp=stamp)
    _append_log(root, f"export_kb compiled {len(written)} page(s)", stamp=stamp)
    return {
        "status": "ok",
        "kb_root": str(root),
        "pages_written": len(written),
        "paths": written,
        "index_path": str(index_path),
    }


def ingest_note(
    title: str,
    content: str,
    *,
    doc_type: str = "kb-report",
    symbols: Sequence[str] = (),
    tags: Sequence[str] = (),
    visibility: str = "public_asset",
    published_at: Optional[str] = None,
    source_url: str = "",
    store: Optional[MemoryStore] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Ingest a research note, theme brief, or post-mortem lesson as an OKF Wiki page."""
    if doc_type not in _DOC_SUBDIR:
        raise ValueError(f"doc_type must be one of {sorted(_DOC_SUBDIR)}, got {doc_type!r}")
    if visibility not in VALID_VISIBILITIES:
        raise ValueError(f"visibility must be one of {sorted(VALID_VISIBILITIES)}, got {visibility!r}")
    title_clean = str(title or "").strip()
    body_clean = str(content or "").strip()
    if not title_clean or not body_clean:
        raise ValueError("title and content must be non-empty")

    ms = store or MemoryStore()
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    iso = stamp.isoformat(timespec="seconds")
    pub_dt = parse_timestamp_utc(published_at) if published_at else stamp
    pub_iso = (pub_dt or stamp).isoformat(timespec="seconds")

    root = kb_root(ms)
    subdir = _DOC_SUBDIR[doc_type]
    slug = _slugify(title_clean)
    path = root / subdir / f"{slug}.md"

    meta: Dict[str, Any] = {
        "type": doc_type,
        "title": title_clean,
        "tags": [str(t).strip() for t in tags if str(t).strip()],
        "intent": title_clean,
        "symbols": [str(s).strip() for s in symbols if str(s).strip()],
        "visibility": visibility,
        "published_at": pub_iso,
        "acquired_at": iso,
        "compiled_at": iso,
        "decay_half_life_days": 0 if doc_type in {"kb-lesson", "kb-theme"} else 90,
    }
    if source_url:
        meta["source_url"] = str(source_url).strip()

    body = f"# {title_clean}\n\n{body_clean}"
    _write_okf_page(path, meta, body)
    _rebuild_index(root, stamp=stamp)
    rel = path.relative_to(root).as_posix()
    _append_log(root, f"ingest_note `{rel}` ({doc_type}/{visibility})", stamp=stamp)
    return {"status": "ok", "path": rel, "full_path": str(path), "visibility": visibility}


def lint_kb(store: Optional[MemoryStore] = None) -> Dict[str, Any]:
    """Validate OKF frontmatter, relative markdown links, and INDEX coverage in ``memory/kb/``."""
    ms = store or MemoryStore()
    root = kb_root(ms)
    if not root.exists():
        return {"status": "ok", "checked": 0, "errors": [], "warnings": ["kb_not_initialized"]}

    errors: List[str] = []
    warnings: List[str] = []
    index_text = (root / "INDEX.md").read_text(encoding="utf-8") if (root / "INDEX.md").exists() else ""
    checked = 0

    for md in sorted(root.rglob("*.md")):
        rel = md.relative_to(root).as_posix()
        if rel == "LOG.md":
            continue
        checked += 1
        text = md.read_text(encoding="utf-8")
        try:
            post = frontmatter.loads(text)
        except Exception as exc:
            errors.append(f"{rel}: invalid frontmatter ({exc})")
            continue
        meta = post.metadata
        for req in ("type", "title", "visibility", "acquired_at"):
            if not meta.get(req):
                errors.append(f"{rel}: missing required frontmatter field '{req}'")
        vis = meta.get("visibility")
        if vis and vis not in VALID_VISIBILITIES:
            errors.append(f"{rel}: invalid visibility {vis!r}")
        for link in _MD_LINK_RE.findall(post.content):
            target = (md.parent / link).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError:
                errors.append(f"{rel}: link escapes kb root -> {link}")
                continue
            if not target.exists():
                errors.append(f"{rel}: broken link -> {link}")
        if rel != "INDEX.md" and f"({rel})" not in index_text:
            warnings.append(f"{rel}: orphan page not listed in INDEX.md")

    return {
        "status": "ok" if not errors else "error",
        "checked": checked,
        "errors": errors,
        "warnings": warnings,
    }


def sync_qmd_index(
    store: Optional[MemoryStore] = None,
    *,
    embed: bool = False,
    qmd_bin: Optional[str] = None,
    collection: Optional[str] = None,
) -> Dict[str, Any]:
    """Ensure ``qmd`` indexes ``memory/kb/`` when the external CLI is installed."""
    cfg = load_config().intel
    bin_name = qmd_bin or cfg.qmd_bin
    coll = collection or cfg.qmd_collection
    exe = shutil.which(bin_name)
    if not exe:
        return {
            "status": "unavailable",
            "reason": "qmd_not_installed",
            "install_hint": "npm install -g @tobilu/qmd",
        }
    root = kb_root(store)
    root.mkdir(parents=True, exist_ok=True)
    steps: List[Dict[str, Any]] = []
    cmds = [
        [exe, "collection", "add", str(root), "--name", coll],
        [exe, "update"],
    ]
    if embed:
        cmds.append([exe, "embed"])
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
            steps.append({"cmd": cmd[1], "rc": proc.returncode, "stderr": proc.stderr[:200]})
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "error", "reason": type(exc).__name__, "detail": str(exc), "steps": steps}
    return {"status": "ok", "collection": coll, "kb_root": str(root), "steps": steps}


def _doc_is_eligible(
    meta: Dict[str, Any],
    *,
    data_root: Path,
    purpose: str,
    excluded: Optional[set[str]] = None,
) -> bool:
    if purpose == "audit":
        return True
    lineage = meta.get("lineage") or {}
    if not isinstance(lineage, dict):
        return False
    src_ids = set(str(s) for s in (lineage.get("source_ids") or ()))
    if src_ids:
        excl = excluded if excluded is not None else Eligibility(data_root).excluded_ids()
        if src_ids & excl:
            return False
    if lineage.get("eligibility_required"):
        if lineage.get("eligibility_status") != "verified":
            return False
    return True


def _load_candidate_kb_docs(
    root: Path,
    *,
    data_root: Path,
    as_of: Optional[datetime],
    backtest_cutoff: Optional[str],
    purpose: str,
    advisory: bool,
) -> List[Dict[str, Any]]:
    if not root.exists():
        return []
    docs: List[Dict[str, Any]] = []
    excluded_ids_cache: Optional[set[str]] = None
    for md in sorted(root.rglob("*.md")):
        rel = md.relative_to(root).as_posix()
        if rel in {"INDEX.md", "LOG.md"}:
            continue
        try:
            post = frontmatter.loads(md.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        meta = dict(post.metadata)
        vis_scope = str(meta.get("visibility") or "private_portfolio")
        if advisory and vis_scope == "private_portfolio":
            continue
        lineage = meta.get("lineage") or {}
        if purpose != "audit" and isinstance(lineage, dict) and lineage.get("source_ids") and excluded_ids_cache is None:
            excluded_ids_cache = Eligibility(data_root).excluded_ids()
        if not _doc_is_eligible(meta, data_root=data_root, purpose=purpose, excluded=excluded_ids_cache):
            continue

        pub_dt = parse_timestamp_utc(meta.get("published_at"))
        acq_dt = parse_timestamp_utc(meta.get("acquired_at"))
        vis_dt = effective_visible_at(pub_dt, acq_dt)
        comp_dt = parse_timestamp_utc(meta.get("compiled_at"))
        if as_of is not None:
            if not is_visible_as_of(vis_dt, as_of, max_cutoff=backtest_cutoff):
                continue
            if comp_dt is not None and not is_visible_as_of(comp_dt, as_of, max_cutoff=backtest_cutoff):
                continue
        elif backtest_cutoff:
            cap_dt = parse_timestamp_utc(f"{backtest_cutoff}T23:59:59+00:00")
            if cap_dt and ((vis_dt and vis_dt > cap_dt) or (comp_dt and comp_dt > cap_dt)):
                continue

        docs.append({
            "doc_id": hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16],
            "path": rel,
            "source_ref": f"kb:{rel}",
            "doc_type": str(meta.get("type") or "kb-report"),
            "title": str(meta.get("title") or md.stem),
            "tags": [str(t).lower() for t in (meta.get("tags") or [])],
            "symbols": [str(s) for s in (meta.get("symbols") or [])],
            "visibility": vis_scope,
            "visible_at": vis_dt.isoformat() if vis_dt else meta.get("acquired_at"),
            "compiled_at": comp_dt.isoformat() if comp_dt else None,
            "decay_half_life_days": float(meta.get("decay_half_life_days") or 0.0),
            "body": post.content,
            "excerpt": post.content.strip()[:400],
        })
    return docs


def _qmd_search(
    query: str,
    *,
    qmd_bin: str,
    collection: str,
    limit: int,
) -> Dict[str, float]:
    exe = shutil.which(qmd_bin)
    if not exe or not query.strip():
        return {}
    try:
        proc = subprocess.run(
            [exe, "search", query, "-c", collection, "--json", "-n", str(limit)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        payload = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}

    rows = payload.get("results", payload) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return {}
    scores: Dict[str, float] = {}
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        raw_path = str(row.get("file") or row.get("path") or row.get("uri") or "").strip()
        if not raw_path:
            continue
        score = float(row.get("score") or (1.0 / (1.0 + idx)))
        scores[raw_path] = max(scores.get(raw_path, 0.0), score)
    return scores


def _tokenize(text: str) -> set[str]:
    tokens = {t for t in re.findall(r"[a-zA-Z0-9_.-]+|[\u4e00-\u9fff]", str(text or "").lower()) if t}
    # Add CJK bigrams for sharper phrase match without external tokenizers.
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", str(text or ""))
    for run in cjk_runs:
        for i in range(len(run) - 1):
            tokens.add(run[i : i + 2])
    return tokens


def search_kb(
    query: str,
    *,
    symbols: Sequence[str] = (),
    role: Optional[str] = None,
    as_of: Optional[datetime] = None,
    top_k: Optional[int] = None,
    store: Optional[MemoryStore] = None,
    purpose: str = "advice",
    backtest_cutoff: Optional[str] = None,
    use_qmd: bool = True,
) -> List[Dict[str, Any]]:
    """Hybrid KB search: ``qmd`` when live & installed, deterministic local fallback otherwise."""
    if as_of is not None and as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if role is not None and role.lower() not in VALID_ROLES:
        raise ValueError(f"invalid role {role!r}")

    cfg = load_config().intel
    k = top_k if top_k is not None else cfg.kb_top_k
    ms = store or MemoryStore()
    root = kb_root(ms)
    advisory = is_advisory_mode()
    anchor = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)

    docs = _load_candidate_kb_docs(
        root,
        data_root=ms.data_root,
        as_of=as_of,
        backtest_cutoff=backtest_cutoff,
        purpose=purpose,
        advisory=advisory,
    )
    if not docs:
        return []

    if role is not None:
        primary_sym = symbols[0] if len(symbols) == 1 else None
        docs = filter_for_role(role, kb_docs=docs, radar_topics=[], target_symbol=primary_sym)["kb_docs"]
        if not docs:
            return []

    qmd_hits: Dict[str, float] = {}
    if use_qmd and as_of is None and backtest_cutoff is None:
        qmd_hits = _qmd_search(query, qmd_bin=cfg.qmd_bin, collection=cfg.qmd_collection, limit=max(k * 3, 15))

    q_tokens = _tokenize(query)
    wanted_syms = {str(s).upper() for s in symbols if str(s).strip()}
    scored: List[Dict[str, Any]] = []
    for d in docs:
        doc_syms = {s.upper() for s in d["symbols"]}
        sym_hit = bool(wanted_syms & doc_syms)
        if wanted_syms and doc_syms and not sym_hit and not q_tokens:
            continue

        qmd_score = 0.0
        if qmd_hits:
            for hit_path, sc in qmd_hits.items():
                if hit_path.endswith(d["path"]) or d["path"] in hit_path:
                    qmd_score = max(qmd_score, sc)

        hay_tokens = _tokenize(f"{d['title']} {' '.join(d['tags'])} {' '.join(d['symbols'])} {d['body']}")
        lex_overlap = len(q_tokens & hay_tokens) / max(len(q_tokens), 1) if q_tokens else 0.0
        sym_boost = 1.5 if sym_hit else 0.0
        base = qmd_score * 2.0 + lex_overlap + sym_boost

        if (q_tokens or wanted_syms) and base <= 0.0:
            continue

        vis_dt = parse_timestamp_utc(d.get("visible_at")) or anchor
        age_hours = max(0.0, (anchor - vis_dt).total_seconds() / 3600.0)
        decay = temporal_decay(age_hours, d["decay_half_life_days"] * 24.0)
        final_score = round((base if base > 0 else 0.1) * decay, 4)
        scored.append({**d, "score": final_score})

    scored.sort(key=lambda item: (-item["score"], item["path"]))
    return scored[:k]


__all__ = [
    "export_kb",
    "ingest_note",
    "kb_root",
    "lint_kb",
    "search_kb",
    "sync_qmd_index",
]
