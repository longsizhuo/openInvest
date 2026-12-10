"""Read both sealed CIO arms and the forward prices frozen by the November paired campaign."""

from bisect import bisect_right
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from openinvest.calc.cashflow import Posting
from openinvest.calc.user_alpha import HorizonInputs
from scripts.research.regret_window import ResearchWindow, session_history


AUDIT = "paired-campaign-audit-20261107"
RUNS = {"before": "halfyear-deepseek-before-v2-20261107", "after": "halfyear-deepseek-after-v5-20261107"}
# evaluation-protocol-v1.outcomes.missing_last_session: this day's prices were captured intraday.
INTRADAY_CAPTURE = date(2026, 11, 6)
PRICE_SOURCES = {"yfinance", "yfinance_backfill", "yfinance_max"}


def _verified(path: Path, digest: str) -> bytes:
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"archive checksum mismatch: {path}")
    return data


def _marks(symbol, rows):
    days, marks = [], []
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day.weekday() >= 5 or day >= INTRADAY_CAPTURE or row["source"] == "user_csv_xauusd":
            continue
        if days and day <= days[-1]:
            raise ValueError(f"unordered or duplicate price session for {symbol}: {day}")
        days.append(day)
        mark = None
        if row["source"] in PRICE_SOURCES and row["volume"] and row["volume"] > 0 and row["close"] is not None:
            close = Decimal(str(row["close"]))
            if close.is_finite() and close > 0:
                mark = Posting(symbol, "archived_session_close", day, close, close)
        marks.append(mark)
    return days, marks


def _proposal(attempt, record, lineage):
    report = record["result"]["report"]
    memo = report["cio_memo"]
    raw = record["result"]["verdict"]["_raw_proposal"]
    original = report.get("cio_raw_response") or (memo if memo.startswith("VERDICT:") else None)
    # The legacy arm recorded no raw CIO pointer. Its other five role texts
    # are archived verbatim, so leave their receipts out of the CIO search.
    other_roles = ("macro_view", "quant_view", "risk_view", "quant_adjusted", "risk_adjusted")
    excluded = {sha256(report[role].encode()).hexdigest() for role in other_roles} if not original else set()
    cio_digest = sha256(original.encode()).hexdigest() if original else None
    for receipt in lineage["responses"]:
        if receipt["text_sha256"] in excluded or (cio_digest and cio_digest != receipt["text_sha256"]):
            continue
        source = attempt / "calls" / Path(receipt["path"]).parent.name / "response.json"
        response = json.loads(_verified(source, receipt["sha256"]))
        text = response["text"]
        if text.startswith("{"):
            proposal = json.loads(text)
            if proposal.get("memo") != memo:
                continue
        elif text == memo and text.startswith("VERDICT:"):
            # Six original line-form replies contain both a verdict line and the alternatives JSON.
            fields = dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)
            proposal = dict(verdict=fields["VERDICT"], alternatives=json.loads(fields["ALTERNATIVES_JSON"]),
                            memo=text, hold_reason=fields["HOLD_REASON"])
        else:
            continue
        if response["actual_model_call"] is not True or proposal["verdict"] != raw["verdict"] or (
            proposal["alternatives"] != raw["alternatives"]
        ):
            raise ValueError(f"CIO decision disagrees with sealed parsed proposal: {source}")
        return proposal, source
    raise ValueError(f"sealed CIO response missing: {attempt}")


def sealed_rates(root: Path, costs: Path):
    hashes = json.loads((root / "cross-asset-baseline-dec02/baseline_provenance.json").read_bytes())["source_hashes"]
    cost_hash, = (v for k, v in hashes.items() if k.endswith("/experiments/signal-eval/out/signals_per_asset.json"))
    cost_records = json.loads(_verified(costs, cost_hash), parse_float=Decimal)["results"]
    return {r["asset"]: r["cost_per_side"] for r in cost_records}


def sealed_thresholds(root: Path):
    before = root / RUNS["before"]
    files = json.loads((before / "study-seal.json").read_bytes())["files"]
    return json.loads(_verified(before / "frozen-config.json", files["frozen-config.json"]))["tunable"]["regime"]


def sealed_market(root: Path, costs: Path, files: dict):
    """Load registered daily session calendars and per-side fee assumptions."""
    before = root / RUNS["before"]
    history = json.loads(_verified(before / "frozen-price-history-full.json", files["frozen-price-history-full.json"]))
    calendars = {symbol: _marks(symbol, history[symbol]) for symbol in ("GC=F", "NDQ.AX")}
    return calendars, sealed_rates(root, costs)


def paired_windows(root: Path, costs: Path, *, include_input: bool = False) -> Iterator[tuple[dict, ResearchWindow]]:
    """Yield the original before/after proposals on the same one-unit comparison window."""
    audit = root / AUDIT
    checksums = json.loads((audit / "artifact-manifest.json").read_bytes())
    pairs = json.loads(_verified(audit / "case-comparison.json", checksums["case-comparison.json"]))
    rows = json.loads(_verified(audit / "response-lineage.json", checksums["response-lineage.json"]))
    lineage = {(r["case_id"], r["arm"]): r for r in rows}
    before = root / RUNS["before"]
    files = json.loads((before / "study-seal.json").read_bytes())["files"]
    registered = json.loads(_verified(before / "cases.json", files["cases.json"]))
    expected = {(r["id"], r["symbol"], r["session_date"]) for r in registered}
    actual = {(r["case_id"], r["symbol"], r["date"]) for r in pairs}
    if (actual != expected or len(pairs) != len(expected) or len(rows) != len(lineage)
            or set(lineage) != {(r["case_id"], arm) for r in pairs for arm in RUNS}):
        raise ValueError("case comparison or arm lineage differs from the registered selection")

    calendars, rates = sealed_market(root, costs, files)
    thresholds = sealed_thresholds(root)
    histories = {symbol: session_history(symbol, *calendar, thresholds) for symbol, calendar in calendars.items()}
    for case in pairs:
        cid, symbol = case["case_id"], case["symbol"]
        days, marks = calendars[symbol]
        decision_day = date.fromisoformat(case["date"])
        cutoff = datetime.combine(decision_day + timedelta(days=1), time(0), timezone.utc)
        start = bisect_right(days, decision_day)
        quote = marks[start - 1] if start and days[start - 1] == decision_day else None
        origin = marks[start] if start < len(marks) else None
        window = ResearchWindow(origin, tuple(marks[start + 1:]), Decimal(1), Decimal(1), "modeled_cost",
                                "" if origin else "no qualified next-session close", rates[symbol],
                                HorizonInputs(decision_day, quote, histories[symbol]))
        for arm, run in RUNS.items():
            row = lineage[cid, arm]
            comparison = case[arm]
            if not (case["same_bundle_bytes"] and row["input_sha256"] == case["input_sha256"]
                    and row["attempt"] == comparison["attempt"] and row["matches"]["cio"]):
                raise ValueError(f"unmatched paired input, attempt or CIO: {cid}/{arm}")
            bundle = json.loads(_verified(root / run / "input-bundles" / f"{cid}.json", case["input_sha256"]))
            registered_case = bundle["case"]
            if registered_case["id"] != cid or registered_case["session_date"] != case["date"] or (
                datetime.fromisoformat(registered_case["information_cutoff"]) != cutoff
            ):
                raise ValueError(f"sealed cutoff differs from the registered decision session: {cid}/{arm}")
            attempt = root / run / "runs" / cid / Path(row["attempt"]).name
            result = json.loads(_verified(attempt / "result.json", row["result_sha256"]))
            proposal, source = _proposal(attempt, result, row)
            status = result["result"]["verdict"]["decision_status"]
            if result["case_id"] != cid or proposal["verdict"] != comparison["raw_direction"] or (
                status != comparison["decision_status"]
            ):
                raise ValueError(f"case, direction or disposition differs from sealed pair: {cid}/{arm}")
            yield {
                **({"sealed_input": bundle} if include_input else {}),
                "case_id": cid, "cohort": "paired", "arm": arm, "product": symbol,
                "information_cutoff": cutoff.isoformat(),
                "archive_cohort": case["cohort"], "action": proposal["verdict"], "disposition": status,
                "terminal_status": row["terminal"], "model_output_valid": result["model_output_valid"],
                "review_status": comparison["reasoning_status"], "final_direction": comparison["final_direction"],
                "source": str(source.relative_to(root)), "proposal": proposal,
            }, window
