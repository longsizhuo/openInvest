"""Stage verified-session candidates from paired official Bank of Taiwan captures."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from openinvest.core.decision_evidence import _write_once
from openinvest.core.evidence_eligibility import Eligibility, EvidenceIntegrityError, digest, read_sealed_record
from openinvest.core.memory_store import MemoryStore, _atomic_write_text, _file_lock
from openinvest.services.native_bank_calendar import NATIVE_BANK_TAPE_MAX_AGE, holiday_tape_bridge
from openinvest.services.native_bank_capture import _bounded_body, _MAX_CAPTURE, load_original_bank_capture
from openinvest.services.news_collection import RawCollection
from openinvest.services.review_plans import _BANK_GOLD_SOURCE, _BANK_GOLD_SYMBOL
from openinvest.utils.market_observation import utc_time

_BANK_ZONE = timezone(timedelta(hours=8))
_SESSION_CLOSE = time(20)
_DAILY_PATHS = {"/gold/chart/year/CNY/1", "/gold/chart/ltm/CNY/1"}
_DAY_PATH = re.compile(r"/gold/chart/([0-9]{4}-[0-9]{2}-[0-9]{2})/CNY//1")
_TITLES = {"Historical Price of Gold Passbook - After Business Hours", "歷史盤後交易黃金存摺牌價",
           "歷史盤後交易黃金存摺牌價(日期範圍)"}
_PRICE = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}")


@dataclass(frozen=True)
class Capture:
    url: str
    requested_at: datetime
    received_at: datetime
    body: bytes


def _path(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "rate.bot.com.tw" or parts.fragment
            or parts.query not in ("", "Lang=en-US", "Lang=zh-TW")):
        raise ValueError("unsupported_bank_chart_source")
    return parts.path


def _cells(capture, first_column):
    from bs4 import BeautifulSoup

    html = _bounded_body(capture.body).decode("utf-8-sig")
    if not html.rstrip().casefold().endswith("</html>"):
        raise ValueError("official_bank_completed_chart_unavailable_or_truncated")
    soup = BeautifulSoup(html, "html.parser")
    titles = soup.select("span#h1_id")
    if len(titles) != 1 or " ".join(titles[0].stripped_strings) not in _TITLES:
        raise ValueError("official_bank_completed_chart_unavailable")
    columns = (
        [first_column, "Currency of Price", "Weight", "Buying Price", "Selling Price"],
        ["日期" if first_column == "Date" else "時間", "牌價幣別", "商品重量", "本行買入價格", "本行賣出價格"],
    )
    tables = [table for table in soup.find_all("table")
              if [" ".join(cell.stripped_strings) for cell in table.select("thead th")] in columns]
    if len(tables) != 1:
        raise ValueError("official_bank_chart_columns_ambiguous_or_changed")
    rows = []
    for tr in tables[0].select("tbody tr"):
        row = [" ".join(cell.stripped_strings) for cell in tr.find_all("td", recursive=False)]
        if (len(row) != 5 or row[1] not in ("Chinese Yuan (CNY)", "人民幣 (CNY)", "人民幣(CNY)")
                or re.sub(r"\s+", "", row[2]) not in ("1g", "1公克", "1克")
                or not all(_PRICE.fullmatch(value) for value in row[3:])):
            raise ValueError("official_bank_chart_row_source_or_unit_unverified")
        bid, ask = (Decimal(value.replace(",", "")) for value in row[3:])
        if not 0 < bid <= ask:
            raise ValueError("official_bank_chart_price_crossed")
        rows.append((row[0], bid, ask))
    if not rows:
        raise ValueError("official_bank_chart_rows_missing")
    labels = {" ".join(cell.stripped_strings) for cell in soup.select(".value")}
    return labels, rows


def daily_bank_pairs(capture):
    if _path(capture.url) not in _DAILY_PATHS:
        raise ValueError("unsupported_bank_daily_chart_source")
    _, rows = _cells(capture, "Date")
    pairs = {}
    for label, bid, ask in rows:
        day = datetime.strptime(label, "%Y/%m/%d").date()
        if day in pairs:
            raise ValueError("duplicate_bank_daily_session")
        pairs[day] = bid, ask
    return pairs


def final_bank_posting(capture):
    path = _DAY_PATH.fullmatch(_path(capture.url))
    if path is None:
        raise ValueError("unsupported_bank_intraday_chart_source")
    day = date.fromisoformat(path[1])
    labels, rows = _cells(capture, "Time")
    if f"{day:%Y/%m/%d}" not in labels:
        raise ValueError("official_bank_intraday_session_mismatch")
    clocks = [datetime.strptime(item[0], "%H:%M").time() for item in rows]
    if clocks != sorted(set(clocks)) or not time(16) <= clocks[-1] <= _SESSION_CLOSE:
        raise ValueError("official_bank_intraday_timeline_unverified")
    return day, datetime.combine(day, clocks[-1], _BANK_ZONE), rows[-1][1:]


def _assemble(daily, intradays, now, *, allow_holiday_bridge=True):
    dated = daily_bank_pairs(daily)
    requested, received = utc_time(daily.requested_at), utc_time(daily.received_at)
    if not requested or not received or not now or not requested <= received <= now:
        raise ValueError("bank_daily_capture_clock_unverified")
    if max(dated) > received.astimezone(_BANK_ZONE).date():
        raise ValueError("bank_daily_capture_contains_future_session")
    completed = sorted(day for day in dated if datetime.combine(day, _SESSION_CLOSE, _BANK_ZONE) <= requested)
    if not completed:
        raise ValueError("bank_completed_daily_sessions_unavailable")
    proofs = {}
    for capture in intradays:
        day, observed, sides = final_bank_posting(capture)
        start, at = utc_time(capture.requested_at), utc_time(capture.received_at)
        if (day in proofs or day not in completed or not start or not at
                or not datetime.combine(day, _SESSION_CLOSE, _BANK_ZONE) <= start <= at <= now):
            raise ValueError("bank_completed_intraday_capture_clock_or_scope_unverified")
        if dated[day] != sides:
            raise ValueError("bank_intraday_final_pair_differs_from_daily")
        proofs[day] = (capture, {
            "bid": float(sides[0]), "ask": float(sides[1]), "observed_at": observed.astimezone(timezone.utc).isoformat(),
            "received_at": max(received, at).isoformat(),
        })
    suffix = []
    missing = None
    for day in reversed(completed):
        if day not in proofs:
            missing = day.isoformat()
            break
        suffix.append(proofs[day])
    if not suffix:
        raise ValueError("latest_bank_completed_session_missing_intraday_proof")
    suffix.reverse()
    quotes = [row for _, row in suffix]
    last_observed = utc_time(quotes[-1]["observed_at"])
    bridge = holiday_tape_bridge(last_observed) if allow_holiday_bridge else None
    expiry = utc_time(bridge["next_closes_at"]) if bridge else last_observed + NATIVE_BANK_TAPE_MAX_AGE
    if now >= expiry:
        raise ValueError("bank_completed_tape_already_stale")
    tape = {"contract": "openinvest.native_bank_tape.v1", "symbol": _BANK_GOLD_SYMBOL, "source_id": _BANK_GOLD_SOURCE,
            "currency": "CNY", "unit": "g", "origin": "live", "series": "completed_after_hours",
            "valid_until": expiry.isoformat(), "quotes": quotes, "first_missing_prior_session": missing}
    if bridge:
        tape["holiday_bridge"] = bridge
    return tape, [capture for capture, _ in suffix]


def _series(tape):
    return [{"observed_at": utc_time(row["observed_at"]).isoformat(), "bid": float(row["bid"]), "ask": float(row["ask"])}
            for row in tape["quotes"]]


def _candidate_id(tape):
    series = _series(tape)
    if "holiday_bridge" in tape:
        return digest({"series": series, "holiday_bridge": tape["holiday_bridge"]})
    return digest(series)


def _session(row):
    return utc_time(row["observed_at"]).astimezone(_BANK_ZONE).date()


def _path_for(store, candidate_id):
    if not isinstance(candidate_id, str) or not re.fullmatch(r"[a-f0-9]{64}", candidate_id):
        raise ValueError("invalid_bank_tape_candidate_id")
    return store.root / ".evidence/native-bank-tapes" / (candidate_id + ".json")


def _candidate(store, candidate_id):
    value = read_sealed_record(_path_for(store, candidate_id), id_field="candidate_id")["payload"]
    if (candidate_id != _candidate_id(value["tape"])
            or value["review_id"] != "native_bank_tape:" + digest(value["tape"])):
        raise EvidenceIntegrityError("bank_tape_candidate_integrity_check_failed")
    return value


def _continuity_hint(pointer):
    return pointer.with_name("native-bank-tape-continuity.json")


def _continuity_bindings(pointer):
    try:
        data = _continuity_hint(pointer).read_bytes()
    except FileNotFoundError:
        return {}
    value = json.loads(data)
    if (not isinstance(value, dict) or len(value) > 2
            or any(not re.fullmatch(r"native_bank_tape:[0-9a-f]{64}", key)
                   or not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{64}", candidate)
                   for key, candidate in value.items())):
        raise EvidenceIntegrityError("invalid_bank_tape_continuity_manifest")
    return value


def _approved_candidate(store, gate, candidate_id, *, required=False):
    try:
        value = _candidate(store, candidate_id)
    except FileNotFoundError as exc:
        if required:
            raise EvidenceIntegrityError("referenced_bank_tape_candidate_missing") from exc
        return None  # A manually granted legacy tape can have no staged candidate.
    return value if gate.allows(value["review_id"], value["tape"], "advice") else None


def _displaced_candidate(store, gate, pointer, successor):
    candidate_id = _continuity_bindings(pointer).get("native_bank_tape:" + digest(successor))
    return _approved_candidate(store, gate, candidate_id, required=True) if candidate_id else None


def _continuity_candidates(store):
    pointer = store.data_root / "integrity/native-bank-tape.json"
    gate = Eligibility(store.data_root)
    with _file_lock(pointer):
        try:
            data = pointer.read_bytes()
        except FileNotFoundError:
            return ()
        prior = json.loads(data)
        current = _approved_candidate(store, gate, _candidate_id(prior))
        displaced = _displaced_candidate(store, gate, pointer, prior)
    candidates = []
    if current and current["tape"] == prior:
        candidates.append(current)
    if displaced:
        candidates.append(displaced)
    return candidates


def _continuity_captures(store, daily, intradays, tape, now, prior_candidate):
    """Recover missing paired originals from one approved source tape."""
    missing = tape["first_missing_prior_session"]
    if missing is None:
        return {}
    # A prior tape can expire as current advice while its independently
    # journaled original responses remain usable for source verification.
    prior = prior_candidate["tape"]
    old = {_session(row): row for row in _series(prior)}
    new = {_session(row): row for row in _series(tape)}
    shared = old.keys() & new.keys()
    # When only today's capture was supplied, the first gap must be the
    # prior head. The loop below independently verifies that exact paired
    # original against the daily chart before carrying any older sessions.
    if (any(old[day] != new[day] for day in shared)
            or (not shared and max(old).isoformat() != missing)):
        return {}
    originals = list(zip(prior["quotes"], prior_candidate["intraday_captures"], strict=True))
    supplied = {final_bank_posting(capture)[0] for capture in intradays}
    dated = daily_bank_pairs(daily)

    recovered = {}
    for row, original in reversed(originals):
        day = _session(row)
        if day.isoformat() > missing or day in supplied:
            continue
        capture = _restore_capture(store, original)
        posted_day, observed, sides = final_bank_posting(capture)
        if (posted_day != day or observed != utc_time(row["observed_at"])
                or tuple(map(float, sides)) != (row["bid"], row["ask"])
                or not capture.requested_at or not capture.received_at
                or not datetime.combine(day, _SESSION_CLOSE, _BANK_ZONE) <= capture.requested_at <= capture.received_at):
            raise EvidenceIntegrityError("bank_tape_original_no_longer_matches_prior_session")
        if sides != dated.get(day) or capture.received_at > now:
            break
        recovered[capture] = original
    return recovered


def stage_completed_tape(store, daily, intradays, *, now=None):
    """Stage the contiguous final segment of independently comparable daily fixes."""
    now = utc_time(now or datetime.now(timezone.utc))
    intradays = tuple(intradays)
    tape, captures = _assemble(daily, intradays, now)
    continuity = {}
    if tape["first_missing_prior_session"]:
        for prior in _continuity_candidates(store):
            recovered = _continuity_captures(store, daily, (*intradays, *continuity), tape, now, prior)
            if recovered:
                # The candidate still needs review for this exact new daily
                # response. An older grant provides source discovery only.
                continuity.update(recovered)
                tape, captures = _assemble(daily, (*intradays, *continuity), now)
    candidate_id = _candidate_id(tape)
    path = _path_for(store, candidate_id)
    with _file_lock(path):
        try:
            return _candidate(store, candidate_id)
        except FileNotFoundError:
            pass  # New candidate; the raw captures will be persisted below.
        journal = RawCollection(store.data_root)
        with closing(journal.db):
            originals = []
            for original in (daily, *captures):
                if original in continuity:
                    originals.append(continuity[original])
                    continue
                receipt = journal.snapshot(_BANK_GOLD_SOURCE, original.url, original.body, utc_time(original.received_at),
                                           requested_at=utc_time(original.requested_at))
                originals.append({"capture_id": receipt["response_capture_id"], "sha256": receipt["response_sha256"]})
        value = {"candidate_id": candidate_id, "tape": tape, "review_id": "native_bank_tape:" + digest(tape),
                 "daily_capture": originals[0], "intraday_captures": originals[1:]}
        _write_once(path, value)
        return value


def _restore_capture(store, ref):
    receipt, body = load_original_bank_capture(store, ref["capture_id"], ref["sha256"])
    return Capture(receipt["fetched_from"], utc_time(receipt["requested_at"]), utc_time(receipt["fetched_at"]), body)


def _publication_path(store, tape):
    return store.root / ".evidence/native-bank-tape-publications" / (digest(tape) + ".json")


def _record_publication(store, candidate, at):
    path = _publication_path(store, candidate["tape"])
    try:
        previous = read_sealed_record(path)["payload"]
    except FileNotFoundError:
        _write_once(path, {"tape_id": candidate["review_id"], "candidate_sha256": digest(candidate),
                           "published_at": at.isoformat()})
        return
    if (previous["tape_id"] != candidate["review_id"] or previous["candidate_sha256"] != digest(candidate)
            or utc_time(previous["published_at"]) is None):
        raise EvidenceIntegrityError("bank_tape_publication_binding_mismatch")


def _published_candidate(store, tape, cutoff):
    try:
        receipt = read_sealed_record(_publication_path(store, tape))
    except FileNotFoundError:
        return None  # Independently granted tapes need not have been published by this bridge.
    publication = receipt["payload"]
    at = utc_time(publication["published_at"])
    if at is None:
        raise EvidenceIntegrityError("bank_tape_publication_has_invalid_time")
    if at > cutoff:
        return None
    gate = Eligibility(store.data_root)
    value = _approved_candidate(store, gate, _candidate_id(tape), required=True)
    if value is None:
        return None
    if (value["tape"] != tape or publication["tape_id"] != value["review_id"]
            or publication["candidate_sha256"] != digest(value)
            or len(value["intraday_captures"]) != len(tape["quotes"])):
        raise EvidenceIntegrityError("bank_tape_publication_binding_mismatch")
    return value, at, receipt["sha256"], gate


def verified_holiday_bridge(store, tape, cutoff):
    """Return the exact holiday candidate verified by the evidence cutoff."""
    cutoff = utc_time(cutoff)
    quotes = tape.get("quotes") if isinstance(tape, dict) else None
    if cutoff is None or not isinstance(quotes, list) or not quotes or not isinstance(quotes[-1], dict):
        return None
    bridge = holiday_tape_bridge(utc_time(quotes[-1].get("observed_at")))
    if not bridge or tape.get("holiday_bridge") != bridge:
        return None
    expiry = utc_time(bridge["next_closes_at"])
    if utc_time(tape.get("valid_until")) != expiry or cutoff >= expiry:
        return None
    published = _published_candidate(store, tape, cutoff)
    if published is None:
        return None
    value, _, _, gate = published
    excluded = gate.excluded_ids()
    refs = (value["daily_capture"], *value["intraday_captures"])
    if any({"source_capture:" + ref["capture_id"], "source_response:" + ref["sha256"]} & excluded for ref in refs):
        return None
    return value["candidate_id"]


def historical_holiday_tape_qualified(store, candidate_id, tape_id, *, as_of):
    """Check the original published tape after the current pointer has moved."""
    if not isinstance(candidate_id, str) or not re.fullmatch(r"[0-9a-f]{64}", candidate_id):
        return False
    try:
        candidate = _candidate(store, candidate_id)
    except FileNotFoundError as exc:
        raise EvidenceIntegrityError("referenced_bank_tape_candidate_missing") from exc
    return (candidate["review_id"] == tape_id
            and verified_holiday_bridge(store, candidate["tape"], as_of) == candidate_id)


def verified_same_day_close(store, tape, cutoff):
    """Bind the current Taipei close to its published, unwithdrawn pair of originals."""
    cutoff = utc_time(cutoff)
    quotes = tape.get("quotes") if isinstance(tape, dict) else None
    if cutoff is None or not isinstance(quotes, list) or not quotes or not isinstance(quotes[-1], dict):
        return None
    last = quotes[-1]
    observed = utc_time(last.get("observed_at"))
    session = cutoff.astimezone(_BANK_ZONE).date()
    if (observed is None or observed.astimezone(_BANK_ZONE).date() != session
            or cutoff < datetime.combine(session, _SESSION_CLOSE, _BANK_ZONE)):
        return None
    published = _published_candidate(store, tape, cutoff)
    if published is None:
        return None
    value, at, publication_sha256, gate = published
    refs = (value["daily_capture"], value["intraday_captures"][-1])
    excluded = gate.excluded_ids()
    if any({"source_capture:" + ref["capture_id"], "source_response:" + ref["sha256"]} & excluded for ref in refs):
        return None
    daily, intraday = (_restore_capture(store, ref) for ref in refs)
    # Reproduce the admitted head, not the full year of intraday captures.
    proof, _ = _assemble(daily, [intraday], at, allow_holiday_bridge="holiday_bridge" in tape)
    if proof["quotes"] != [last]:
        raise EvidenceIntegrityError("bank_tape_published_close_no_longer_matches_original")
    return publication_sha256


def publish_reviewed_tape(store, candidate_id, *, now=None):
    """Verify the stored originals again and publish only the independently approved tape."""
    value = _candidate(store, candidate_id)
    at = utc_time(now or datetime.now(timezone.utc))
    tape, _ = _assemble(_restore_capture(store, value["daily_capture"]),
                        [_restore_capture(store, row) for row in value["intraday_captures"]], at,
                        allow_holiday_bridge="holiday_bridge" in value["tape"])
    if tape != value["tape"]:
        raise ValueError("bank_tape_originals_do_not_reproduce_candidate")
    pointer = store.data_root / "integrity/native-bank-tape.json"
    gate = Eligibility(store.data_root)
    with _file_lock(gate.directory / "governance"), _file_lock(pointer):
        if not gate.allows(value["review_id"], tape, "advice"):
            raise ValueError("native_bank_tape_approval_missing")
        displaced = None
        try:
            prior_bytes = pointer.read_bytes()
        except FileNotFoundError:
            prior_bytes = None
        if prior_bytes is not None:
            prior = json.loads(prior_bytes)
            old, new = _series(prior), _series(tape)
            if _session(old[-1]) > _session(new[-1]):
                raise ValueError("bank_tape_would_move_live_pointer_back")
            prior_id = "native_bank_tape:" + digest(prior)
            prior_expiry = utc_time(prior.get("valid_until"))
            extends_scheduled_coverage = (
                "holiday_bridge" in tape and prior_expiry is not None and utc_time(tape["valid_until"]) > prior_expiry
            )
            if old == new and not extends_scheduled_coverage and gate.allows(prior_id, prior, "advice"):
                if prior == tape:
                    _record_publication(store, value, at if now is not None else datetime.now(timezone.utc))
                return "already_current"
            by_day = {_session(row): row for row in new}
            if prior_id not in gate.excluded_ids():
                if any(_session(row) in by_day and by_day[_session(row)] != row for row in old):
                    raise ValueError("bank_tape_correction_requires_source_resolution")
                if old[-1] == new[-1] and len(new) < len(old):
                    raise ValueError("bank_tape_would_shorten_the_same_history")
            if any(_session(row) not in by_day for row in old):
                confirmed = _approved_candidate(store, gate, _candidate_id(prior))
                if confirmed and confirmed["tape"] == prior:
                    displaced = confirmed
            if displaced is None:
                retained = _displaced_candidate(store, gate, pointer, prior)
                if retained and any(by_day.get(_session(row)) != row for row in _series(retained["tape"])):
                    displaced = retained
        if displaced is not None:
            # Retain the current binding during the pointer swap. A crash
            # before the swap leaves the old live tape and its hint usable.
            bindings = {}
            if previous_hint := _continuity_bindings(pointer).get(prior_id):
                bindings[prior_id] = previous_hint
            bindings[value["review_id"]] = displaced["candidate_id"]
            _atomic_write_text(_continuity_hint(pointer), json.dumps(bindings, sort_keys=True) + "\n")
        _atomic_write_text(pointer, json.dumps(tape, ensure_ascii=False, sort_keys=True) + "\n")
        _record_publication(store, value, at if now is not None else datetime.now(timezone.utc))
        if displaced is None:
            _continuity_hint(pointer).unlink(missing_ok=True)
    return "published"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("stage").add_argument("--manifest", type=Path, required=True)
    commands.add_parser("publish").add_argument("--candidate-id", required=True)
    args = parser.parse_args()
    store = MemoryStore(args.data_root / "memory")
    if args.command == "publish":
        print(publish_reviewed_tape(store, args.candidate_id))
        return
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    def capture(row):
        with (args.manifest.parent / row["html"]).open("rb") as file:
            return Capture(row["url"], utc_time(row["requested_at"]), utc_time(row["received_at"]), file.read(_MAX_CAPTURE + 1))
    value = stage_completed_tape(store, capture(manifest["daily"]), map(capture, manifest["intraday"]))
    print(json.dumps({"candidate_id": value["candidate_id"], "review_id": value["review_id"],
                      "first_missing_prior_session": value["tape"]["first_missing_prior_session"]}))


if __name__ == "__main__":
    main()
