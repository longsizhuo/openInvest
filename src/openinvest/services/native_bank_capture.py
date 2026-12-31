"""Stage a captured public Taiwan bank posting for independent approval."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3

from openinvest.core.decision_evidence import _write_once
from openinvest.core.evidence_eligibility import Eligibility, EvidenceIntegrityError, EvidenceUnavailable, digest, read_sealed_record
from openinvest.core.memory_store import MemoryStore, _atomic_write_text, _file_lock
from openinvest.services.news_collection import RawCollection
from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL, _native_bank_observations
from openinvest.utils.market_observation import DEFAULT_QUOTE_MAX_AGE, native_bank_posting_deadline, utc_time
from openinvest.utils.read_only import sqlite_reader

_TPE = timezone(timedelta(hours=8))
_MAX_CAPTURE = 4 * 1024 * 1024
_URL = "https://rate.bot.com.tw/gold/obu"
_TITLE = "外幣計價黃金存摺牌價"
_HEADERS = ["掛牌時間", "幣別", "掛牌單位", "本行買進", "本行賣出"]


def _bounded_body(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= _MAX_CAPTURE:
        raise ValueError("invalid_bank_response_size")
    if raw.startswith(b"\x1f\x8b"):
        raw = _bounded_gzip(raw)
    if not 0 < len(raw) <= _MAX_CAPTURE:
        raise ValueError("invalid_bank_response_size")
    return raw


def _bounded_gzip(raw):
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        body = stream.read(_MAX_CAPTURE + 1)
    if not 0 < len(body) <= _MAX_CAPTURE:
        raise ValueError("invalid_bank_response_size")
    return body


def extract_bank_posting(raw):
    """Extract the published CNY/gram after-hours row from the bank's zh-TW table."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(_bounded_body(raw).decode("utf-8-sig"), "html.parser")
    dates = soup.select("span#h1_small_id")
    modes = soup.select("span#h1_id")
    tables = soup.find_all("table", title=_TITLE)
    if (len(dates) != 1 or len(modes) != 1 or modes[0].get_text("", strip=True) != "盤後交易" + _TITLE
            or len(tables) != 1 or [cell.get_text(strip=True) for cell in tables[0].select("thead th")] != _HEADERS):
        raise ValueError("official_bank_afterhours_table_unavailable")
    rows = [row.find_all("td", recursive=False) for row in tables[0].select("tbody tr")]
    cny = [row for row in rows if len(row) == 5 and row[1].select_one("span.zh-TW_show") is not None
           and row[1].select_one("span.zh-TW_show").get_text(strip=True) == "人民幣"]
    if len(cny) != 1:
        raise ValueError("official_bank_cny_row_ambiguous_or_missing")
    clock, _, weight, bid, ask = [cell.get_text(strip=True) for cell in cny[0]]
    if weight != "1公克" or not all(re.fullmatch(r"[0-9]{1,8}\.[0-9]{2}", value) for value in (bid, ask)):
        raise ValueError("official_bank_price_unit_or_format_changed")
    stamp = datetime.strptime(dates[0].get_text(strip=True) + " " + clock, "%Y/%m/%d %H:%M").replace(tzinfo=_TPE)
    if not (time(16) <= stamp.time() <= time(20) and 0 < Decimal(bid) <= Decimal(ask)):
        raise ValueError("official_bank_posting_outside_session_or_crossed")
    return {"source_id": _BANK_GOLD_SOURCE, "symbol": _BANK_GOLD_SYMBOL, "currency": "CNY", "unit": "g",
            "bid": float(bid), "ask": float(ask), "observed_at": stamp.astimezone(timezone.utc).isoformat()}


def _same_posting(left, right):
    fields = ("source_id", "symbol", "currency", "unit", "bid", "ask")
    return (all(left.get(key) == right.get(key) for key in fields)
            and utc_time(left.get("observed_at")) == utc_time(right.get("observed_at")))


def _candidate_path(store, candidate_id):
    if not isinstance(candidate_id, str) or not re.fullmatch(r"[0-9a-f]{64}", candidate_id):
        raise ValueError("invalid_bank_candidate_id")
    return store.root / ".evidence/native-bank-captures" / (candidate_id + ".json")


def _candidate(store, candidate_id):
    value = read_sealed_record(_candidate_path(store, candidate_id), id_field="candidate_id")["payload"]
    if value["review_id"] != "native_bank_quote:" + digest(value["quote"]):
        raise EvidenceIntegrityError("bank_candidate_integrity_check_failed")
    return value


def stage_bank_posting(store, raw, *, source_url, received_at, now=None):
    """Keep the first eligible receipt for the same economic posting."""
    if source_url not in (_URL, _URL + "?Lang=zh-TW"):
        raise ValueError("unsupported_bank_capture_source")
    posting = extract_bank_posting(raw)
    received, at = utc_time(received_at), utc_time(now or datetime.now(timezone.utc))
    observed = utc_time(posting["observed_at"])
    if not received or not at or not observed <= received <= at or at - observed > DEFAULT_QUOTE_MAX_AGE:
        raise ValueError("bank_capture_clock_unverified_or_stale")
    candidate_id = digest(posting)
    path = _candidate_path(store, candidate_id)
    with _file_lock(path):
        try:
            return _candidate(store, candidate_id)
        except FileNotFoundError:
            pass  # First capture of this economic posting.
        collection = RawCollection(store.data_root)
        with closing(collection.db):
            receipt = collection.snapshot(_BANK_GOLD_SOURCE, source_url, raw, received)
        quote = {**posting, "received_at": received.isoformat(),
                 "snapshot_sha256": receipt["response_sha256"], "origin": "live"}
        value = {"candidate_id": candidate_id, "quote": quote, "review_id": "native_bank_quote:" + digest(quote),
                 "capture_id": receipt["response_capture_id"]}
        _write_once(path, value)
        return value


def load_original_bank_capture(store, capture_id, response_sha256):
    """Return the exact response and its account-scoped acquisition receipt."""
    journal = store.data_root / "db/source_snapshots.sqlite"
    with sqlite_reader(journal) as db:
        if db is None:
            raise EvidenceIntegrityError("bank_capture_original_unavailable")
        db.row_factory = sqlite3.Row
        capture = db.execute("""SELECT c.sha256,c.payload,r.body_gzip
            FROM response_captures c JOIN raw_responses r ON r.sha256=?
            WHERE c.id=?""", (response_sha256, capture_id)).fetchone()
        scope = db.execute("SELECT value FROM raw_collection_meta WHERE key='scope'").fetchone()
    if not capture or not scope:
        raise EvidenceIntegrityError("bank_capture_original_unavailable")
    receipt = json.loads(capture["payload"])
    raw = _bounded_gzip(capture["body_gzip"])
    if (capture["sha256"] != digest(receipt) or capture_id != digest({"scope": scope[0], "packet": receipt})
            or receipt.get("source") != _BANK_GOLD_SOURCE or receipt.get("response_sha256") != response_sha256
            or hashlib.sha256(raw).hexdigest() != response_sha256):
        raise EvidenceIntegrityError("bank_capture_original_mismatch")
    return receipt, raw


def _review_current_posting(store, *, now):
    """Check plans and short-lived opportunities under the publication lock."""
    from openinvest.core.config import load_config
    from openinvest.core.memory_store import MEMORY_ROOT
    from openinvest.jobs.price_sentinel import _check_user_alerts, observe_native_bank_market
    from openinvest.paths import INVEST_ROOT
    from openinvest.services.analysis_targets import eligible_assets
    from openinvest.services.review_plans import NativeBankQuoteUnavailable, load_approved_native_bank_quote, observe_native_bank_quote

    if store.root.resolve() != MEMORY_ROOT.resolve() or store.data_root.resolve() != INVEST_ROOT.resolve():
        # An explicit offline data root can receive evidence without taking
        # analysis settings or dispatch credentials from the active instance.
        return
    policy = load_config(_force_reload=True).event
    if (not policy.sentinel_enabled
            or os.getenv("INVEST_SENTINEL_DRY_RUN", "").lower() in ("1", "true")
            or (store.data_root / "integrity/restore_pending.json").exists()):
        return
    strategy = store.read("strategy")
    if strategy is None or not any(
        target.get("symbol") == _BANK_GOLD_SYMBOL for target in eligible_assets(store, strategy.metadata)
    ):
        return
    try:
        quote = load_approved_native_bank_quote(store, _BANK_GOLD_SYMBOL, now=now, for_plan_review=True)
    except (FileNotFoundError, NativeBankQuoteUnavailable):
        return  # An unqualified or out-of-window receipt cannot satisfy a plan.
    observe_native_bank_quote(store, _BANK_GOLD_SYMBOL, quote, now=now)
    if policy.enabled and now < native_bank_posting_deadline(quote["observed_at"]):
        _check_user_alerts(store, now, False, True)
        observe_native_bank_market(
            store, _BANK_GOLD_SYMBOL, quote, now=now, policy=policy, owned=True, eligible=True,
        )


def _publication_directory(store, day):
    return store.root / ".evidence/native-bank-publications" / day.isoformat()


def _record_publication(store, quote, *, at):
    observed = utc_time(quote["observed_at"])
    path = _publication_directory(store, observed.astimezone(_TPE).date()) / (digest(quote) + ".json")
    try:
        previous = read_sealed_record(path)["payload"]
    except FileNotFoundError:
        _write_once(path, {"published_at": utc_time(at).isoformat(), "quote": quote})
        return
    if previous["quote"] != quote or utc_time(previous["published_at"]) is None:
        raise EvidenceIntegrityError("native_bank_publication_binding_mismatch")


def load_published_bank_prefix(store, quote, *, as_of):
    """Return independently approved observations published by cutoff for this session."""
    cutoff = utc_time(as_of)
    latest = utc_time(quote.get("observed_at")) if isinstance(quote, dict) else None
    if cutoff is None or latest is None or latest > cutoff:
        return []
    day = latest.astimezone(_TPE).date()
    eligibility = Eligibility(store.data_root)
    verified = {}
    directory = _publication_directory(store, day)
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return []
    for path in paths:
        if path.suffix != ".json":
            continue
        item = read_sealed_record(path)["payload"]
        row = item["quote"]
        published = utc_time(item["published_at"])
        observed = utc_time(row["observed_at"])
        received = utc_time(row["received_at"])
        if (path.stem != digest(row) or observed is None or received is None or published is None
                or observed.astimezone(_TPE).date() != day or not observed <= received <= published):
            raise EvidenceIntegrityError("native_bank_publication_identity_or_clock_mismatch")
        if (observed > latest or published > cutoff or published >= native_bank_posting_deadline(observed)
                or any(row.get(key) != quote.get(key) for key in ("source_id", "symbol", "currency", "unit", "origin"))
                or not eligibility.allows("native_bank_quote:" + path.stem, row, "advice")):
            continue
        if observed in verified:
            return []
        verified[observed] = row
    if verified.get(latest) != quote:
        return []
    return [verified[stamp] for stamp in sorted(verified)]


def validate_published_bank_prefix(store, inputs, *, as_of):
    prefix = inputs.get("native_bank_intraday_quotes")
    if prefix is None:
        return
    quote = inputs.get("native_bank_quote")
    if (not isinstance(quote, dict) or not isinstance(prefix, list) or not prefix
            or prefix != load_published_bank_prefix(store, quote, as_of=as_of)):
        raise EvidenceUnavailable("referenced_intraday_bank_posting_changed_or_unqualified")


def publish_reviewed_posting(store, candidate_id, *, now=None):
    """Materialize only an independently approved, still-current quote."""
    value = _candidate(store, candidate_id)
    quote = value["quote"]
    receipt, raw = load_original_bank_capture(store, value["capture_id"], quote["snapshot_sha256"])
    posting = extract_bank_posting(raw)
    if (receipt.get("fetched_from") not in (_URL, _URL + "?Lang=zh-TW")
            or receipt.get("fetched_at") != quote["received_at"]
            or digest(posting) != candidate_id or not _same_posting(posting, quote)):
        raise EvidenceIntegrityError("bank_capture_original_mismatch")
    path = store.data_root / "integrity/native-bank-quote.json"
    with _file_lock(path):
        at = now or datetime.now(timezone.utc)
        _native_bank_observations(store, _BANK_GOLD_SYMBOL, quote, now=at, evidence_mode="live")
        try:
            prior_bytes = path.read_bytes()
        except FileNotFoundError:
            prior_bytes = None
        if prior_bytes is not None:
            prior = json.loads(prior_bytes)
            previous_time, next_time = utc_time(prior.get("observed_at")), utc_time(quote["observed_at"])
            if previous_time is None or next_time < previous_time:
                raise ValueError("bank_posting_would_move_live_pointer_back")
            if previous_time == next_time:
                prior_id = "native_bank_quote:" + digest(prior)
                eligibility = Eligibility(store.data_root)
                if _same_posting(prior, quote) and eligibility.allows(prior_id, prior, "advice"):
                    if prior == quote:
                        _record_publication(store, quote, at=now or datetime.now(timezone.utc))
                        _review_current_posting(store, now=now or datetime.now(timezone.utc))
                    return "already_current"
                if prior_id not in eligibility.excluded_ids():
                    raise ValueError("same_minute_bank_posting_requires_source_resolution")
            else:
                # Keep the old pointer if the plan or outbox write is interrupted.
                # The normal sentinel can still check it, or publication can retry.
                _review_current_posting(store, now=at)
        _atomic_write_text(path, json.dumps(quote, ensure_ascii=False, sort_keys=True) + "\n")
        _record_publication(store, quote, at=now or datetime.now(timezone.utc))
        _review_current_posting(store, now=now or datetime.now(timezone.utc))
    return "published"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    stage = sub.add_parser("stage")
    stage.add_argument("--html", type=Path, required=True)
    stage.add_argument("--source-url", required=True)
    stage.add_argument("--received-at", required=True)
    publish = sub.add_parser("publish")
    publish.add_argument("--candidate-id", required=True)
    args = parser.parse_args()
    store = MemoryStore(args.data_root / "memory")
    if args.command == "stage":
        with args.html.open("rb") as file:
            raw = file.read(_MAX_CAPTURE + 1)
        value = stage_bank_posting(store, raw, source_url=args.source_url, received_at=args.received_at)
        print(json.dumps({key: value[key] for key in ("candidate_id", "review_id")}))
    else:
        print(publish_reviewed_posting(store, args.candidate_id))


if __name__ == "__main__":
    main()
