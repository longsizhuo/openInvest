"""Original Bank of Taiwan replay proposals and native after-hours quote paths."""

from collections.abc import Iterator
import csv
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from openinvest.calc.cashflow import Posting
from openinvest.calc.user_alpha import HorizonInputs
from scripts.research.regret_paired import _verified, sealed_thresholds
from scripts.research.regret_window import ResearchWindow, session_history


BANK = "BOT-CNY-GOLD"
BATCH = Path("bank-opportunity-goal/replay/complete-2026-native-offline-batch")
DENOMINATOR = Path("bank-opportunity-goal/full-2026-source-denominator-independent-dec02")
COVERAGE_SEAL = Path("bank-opportunity-goal/scoring-only-mechanical-baselines-2026-dec02/mechanical-controls-registration.json")
PRIMARY = "primary-30-20261202T191622434892Z.json"
BASELINE = Path("bank-opportunity-goal/replay/baseline")
OFFICIAL = Path("bank-opportunity-goal/official-taiwan-source")
BANK_ZONE = ZoneInfo("Asia/Taipei")


def _read(path: Path, digest: str | None = None):
    data = path.read_bytes()
    if digest is not None and sha256(data).hexdigest() != digest:
        raise ValueError(f"archive checksum mismatch: {path}")
    return json.loads(data)


def _entry(lane: dict) -> Posting | None:
    # The raw CIO clock applies equally to every alternative, including those it never chose.
    if not lane["first_quote_available_before_deadline"]:
        return None
    quote = lane["first_quote_after_completion"]
    observed = datetime.fromisoformat(quote["observed_at"])
    available = datetime.fromisoformat(quote["available_at"])
    if not datetime.fromisoformat(lane["completed_at"]) < observed <= available < datetime.fromisoformat(
        lane["effective_deadline"]
    ):
        raise ValueError("archived bank quote outside the decision lease")
    return Posting(BANK, "first_eligible_posting_after_cio", observed, Decimal(quote["bid"]), Decimal(quote["ask"]))


def _official_close(day):
    return datetime.combine(date.fromisoformat(day), time(20), BANK_ZONE)


def _history(root, daily_hash, calendar, marks):
    """Join the checksum-bound native series through the official daily close tape."""
    baseline_file = "data/bot-cny-afterhours-archived.csv"
    baseline_hash = _read(root / BASELINE / "audit.json")["archived_input_files_sha256"][baseline_file]
    gap_hash = _read(root / OFFICIAL / "provenance.json")["secondary_gap"]["sha256"]
    close_marks = {}
    for path, digest in ((BASELINE / baseline_file, baseline_hash),
                         (OFFICIAL / "bot-cny-secondary-gap.csv", gap_hash),
                         (OFFICIAL / "bot-cny-official-afterhours.csv", daily_hash)):
        for row in csv.DictReader(_verified(root / path, digest).decode().splitlines()):
            if (row["market"], row["currency"], row["unit"]) != ("BOT_CNY_GOLD_PASSBOOK_AFTER", "CNY", "g"):
                raise ValueError(f"historical quote uses another bank product: {path}")
            day = row["date"]
            close_marks[day] = Posting(BANK, "official_session_end_bound", _official_close(day),
                                       Decimal(row["bid"]), Decimal(row["ask"]))
    close_marks.update(marks)
    days = sorted(set(calendar) | close_marks.keys())
    return session_history(BANK, [_official_close(day) for day in days], [close_marks.get(day) for day in days],
                           sealed_thresholds(root))


def bank_windows(root: Path) -> Iterator[tuple[dict, ResearchWindow]]:
    """Yield one original proposal per registered date, retaining missing fills and marks."""
    batch = root / BATCH
    strategy = batch / "strategy-batch"
    scores = strategy / "scoring-only-primary"
    forecast_audit = _read(scores / "forecast-D5-verified.json")
    primary = _read(scores / PRIMARY, forecast_audit["initial_report"]["sha256"])
    scoring = _read(scores / "score-registration.json", primary["score_registration"]["sha256"])
    registration = _read(batch / "registration.json", scoring["original_source_registration"]["sha256"])
    dates = registration["control_only_cases"]
    ids = [day["primary_first_three_postings"] for day in dates]
    if ids != scoring["selection"] or ids != [row["case"] for row in primary["rows"]] or len(set(ids)) != len(ids):
        raise ValueError("bank primary cases differ from the sealed selection")

    denominator = root / DENOMINATOR
    coverage_hash = _read(root / COVERAGE_SEAL)["source_coverage"]["sha256"]
    coverage = _read(denominator / "availability-manifest.json", coverage_hash)["days"]
    calendar = [row["date"] for row in coverage]
    if calendar != sorted(set(calendar)):
        raise ValueError("bank session dates must increase")
    # The independent archive contains a verified two-sided D5 mark for *every*
    # mature daily start. Index these marks by their own dates, not the starting dates.
    prices = _read(denominator / "SCORING-ONLY-D5-pairs.json", primary["independent_terminal_marks"]["evidence"]["sha256"])
    marks = {
        p["D5_date"]: Posting(BANK, "official_session_end_bound", datetime.fromisoformat(p["scheduled_close_for_replay"]),
                             Decimal(p["D5_bid"]), Decimal(p["D5_ask"]))
        for p in prices["all_calendar_complete_daily_pairs"]
    }
    earliest = min(day["session"] for day in dates)
    if any((day["date"] in marks) != day["daily_close_available"] for day in coverage if day["date"] > earliest):
        raise ValueError("bank settlement marks disagree with official daily coverage of the study period")
    history = _history(root, registration["daily"]["sha256"], calendar, marks)
    tranche = Decimal(str(scoring["size_g"]))
    for day, row, forecast in zip(dates, primary["rows"], forecast_audit["rows"], strict=True):
        case = row["case"]
        window, = (w for w in day["windows"] if w["case"] == case)
        packet = _read(batch / window["packet_path"], window["packet_file_sha256"])["input"]
        if packet["instrument"]["symbol"] != BANK:
            raise ValueError(f"wrong bank product for {case}")
        as_of = datetime.fromisoformat(packet["as_of"])
        visible = packet["intraday"][-1]
        observed = datetime.fromisoformat(visible["observed_at"])
        received = datetime.fromisoformat(visible["received_at"])
        if (visible["symbol"], visible["currency"], visible["unit"]) != (BANK, "CNY", "g"):
            raise ValueError(f"wrong product in the bank decision quote: {case}")
        if not observed <= received <= as_of < _official_close(day["session"]) or (
            as_of.astimezone(BANK_ZONE).date().isoformat() != day["session"]
        ):
            raise ValueError(f"bank decision quote is unavailable at the sealed cutoff: {case}")
        quote = Posting(BANK, "decision_cutoff_posting", observed,
                        Decimal(str(visible["bid"])), Decimal(str(visible["ask"])))
        account = packet["account"]
        opening = Decimal(str(account["quantity"]))
        origin = _entry(row["raw_direction_only"])
        if opening < tranche or (origin and Decimal(str(account["cash"])) < tranche * origin.ask):
            raise ValueError(f"registered counterfactual size exceeds paper account for {case}")

        start = calendar.index(day["session"]) + 1
        future = tuple(marks.get(d) for d in calendar[start:])
        d5 = future[4] if len(future) >= 5 else None
        if d5 and calendar[start + 4] != row["terminal_date"]:
            raise ValueError(f"dated D5 session disagrees for {case}")
        if (d5.bid if d5 else None) != (Decimal(row["terminal_bid"]) if row["terminal_bid"] is not None else None):
            raise ValueError(f"dated D5 quotes disagree for {case}")

        folder = strategy / "real-results/windows" / case
        source = folder / "first-output.json"
        first = _read(source, row["attempt_record"]["sha256"])
        if first["case"] != case:
            raise ValueError(f"bank first output belongs to another case: {case}")
        proposal = {}
        if "cio/cio" in first["phase_receipts"]:
            cio = folder / "decision/06-cio"
            receipt = _read(cio / "receipt.json", first["phase_receipts"]["cio/cio"]["sha256"])
            source = cio / "reply.json"
            proposal = json.loads(_read(source, receipt["reply"]["sha256"])["text"])
        if proposal.get("verdict") != row["raw_as_returned"]:
            raise ValueError(f"bank original CIO differs from archived verdict for {case}")
        if forecast["case"] != case or forecast["first_output"] != row["attempt_record"]:
            raise ValueError(f"bank D5 forecast belongs to another proposal: {case}")
        target = row["market_forecast"]
        exact = forecast["exact_five_quoted_sessions"]
        direction = forecast["direction"] if exact else None
        anchor = Decimal(row["anchor_bid"])
        if (forecast["direction"], forecast["horizon"]) != (target["direction"], target["horizon"]):
            raise ValueError(f"archived bank forecast text differs for {case}")
        hit = None
        if direction in ("bullish", "bearish") and d5 and d5.bid != anchor:
            hit = (direction == "bullish") == (d5.bid > anchor)
        if hit != forecast["hit"] or Decimal(forecast["anchor_bid"]) != anchor:
            raise ValueError(f"bank D5 forecast score disagrees for {case}")
        yield {
            "case_id": case, "cohort": "bank", "arm": "original", "product": BANK,
            "information_cutoff": as_of.isoformat(),
            "decision_quote_available_at": received.isoformat(),
            "action": row["raw"], "disposition": (first["first_result"] or {}).get("decision_status"),
            "review_status": row["review"], "published": row["published"],
            "business_disposition": row["business_disposition"], "archive_cohort": row["cohort"],
            "archived_d5_direction": direction, "archived_d5_horizon_evidence": forecast["forecast_horizon_evidence"] if exact else None,
            "archived_d5_cutoff_bid": row["anchor_bid"], "archived_d5_terminal_bid": row["terminal_bid"],
            "archived_d5_terminal_date": row["terminal_date"], "archived_d5_hit": hit,
            "archived_d5_formal_target_bound": target["formal_target_bound"],
            "archived_d5_initial_protocol_matched": target["matched_five_sessions"],
            "source": str(source.relative_to(root)), "proposal": proposal,
        }, ResearchWindow(origin, future, opening, tranche, "quoted_spread_only",
                          "" if origin else "no eligible post-CIO quote before lease expiry",
                          horizon_inputs=HorizonInputs(as_of, quote, history))
