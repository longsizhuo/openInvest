"""Rebuild as-of C4 quantiles for the frozen DSPy v1 and later closed-loop CIO transcripts."""

from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import closing
from datetime import date
from decimal import Decimal
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sqlite3
import tarfile

from openinvest.calc.market_metrics import TRADING_DAYS_2Y
from openinvest.calc.regime_probability import compute_regime_return_frame
from openinvest.calc.regret_utility import HorizonUnavailable
from openinvest.calc.user_alpha import HorizonInputs
from scripts.research.regret_paired import RUNS, _marks, _verified, sealed_market, sealed_rates, sealed_thresholds
from scripts.research.regret_window import (
    CIO_ACTION, CalibrationCase, ResearchWindow, classify_evidence, score_window, session_history, window_policy,
)

V1 = Path("experiments/archive_dspy/dspy_trainset_v1_2024_05_to_11.json")
CLOSED_LOOP = Path("experiments/closed-loop-skill-test/data/holdout_baseline_2025-2026.tar.gz")
V1_HASH = "32bae26b4b19a9f83ce3df263575d4e59758e167a84e90cefa1f36efcb59ebd8"
HOLDOUT_HASH = "42d8d5cfe2a4c3c89442f3b98604706a4cf38a3fddd282cd1063e5f974603c59"
SHANGHAI = "510300.SS"
SNAPSHOT = Path("recovery-runtime-recheck-20261107/primary-raw/db/market_data.db")
# The freeze manifest records this DB checksum and an empty WAL.
SNAPSHOT_HASH = "e597a207a81293ba4e01765c40f75d976612bf4da708d23b255cf12eaba474f0"


def closed_loop_proposals(names):
    if sha256(CLOSED_LOOP.read_bytes()).hexdigest() != HOLDOUT_HASH:
        raise ValueError("closed-loop holdout transcript checksum mismatch")
    with tarfile.open(CLOSED_LOOP, "r:gz") as transcript:
        for member in transcript:
            found = re.fullmatch(r"memory/\.backtest/(\d{4}-\d\d-\d\d)/(\w+)\.md", member.name)
            if found and found[2] in names:
                day, slug = found.groups()
                raw = transcript.extractfile(member).read().decode()
                fields = re.search(r"\*\*Date\*\*: (\S+)\n\*\*Symbol\*\*: (\S+)\n\*\*Verdict\*\*: (\w+)", raw)
                if not fields or fields.groups()[:2] != (day, names[slug]):
                    raise ValueError(f"invalid CIO transcript header: {member.name}")
                yield names[slug], date.fromisoformat(day), fields[3], member.name


def original_actions():
    for row in json.loads(_verified(V1, V1_HASH)):
        yield "fit", row["sym"], date.fromisoformat(row["date"]), CIO_ACTION[row["verdict"]]
    for symbol, day, verdict, _ in closed_loop_proposals({"GC_F": "GC=F", "NDQ_AX": "NDQ.AX"}):
        if day.year == 2025:
            yield "holdout", symbol, day, CIO_ACTION[verdict]


def shanghai_windows(root, costs):
    """Score the archived daily 510300.SS CIO verdicts against the frozen closes."""
    path = (root / SNAPSHOT).resolve()
    with path.open("rb") as source:
        if file_digest(source, "sha256").hexdigest() != SNAPSHOT_HASH:
            raise ValueError(f"archive checksum mismatch: {path}")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        days, marks = _marks(SHANGHAI, db.execute(
            "SELECT date, close, volume, source FROM daily_prices WHERE symbol=? ORDER BY date", (SHANGHAI,)))
    history = session_history(SHANGHAI, days, marks, sealed_thresholds(root))
    rate = sealed_rates(root, costs)[SHANGHAI]
    for symbol, day, verdict, member in sorted(closed_loop_proposals({"510300_SS": SHANGHAI})):
        start = bisect_right(days, day)
        quote = marks[start - 1] if start else None
        origin = marks[start] if start < len(marks) else None
        yield {
            "case_id": f"{symbol}_{day}", "cohort": "closed_loop_daily", "arm": "original", "product": symbol,
            "action": CIO_ACTION[verdict], "information_cutoff": day.isoformat(), "source": str(CLOSED_LOOP),
            "archive_member": member, "proposal": {"verdict": verdict},
        }, ResearchWindow(origin, tuple(marks[start + 1:]), Decimal(1), Decimal(1), "modeled_cost",
                          "missing_next_close", rate, HorizonInputs(day, quote, history))


def market_frame(marks, symbol, thresholds):
    import pandas as pd

    valid = [p for p in marks if p is not None]
    prices = pd.Series([float(p.bid) for p in valid], index=pd.to_datetime([p.at for p in valid]))
    frame = compute_regime_return_frame(prices.to_frame("Close"), symbol, windows=("20d", "60d"),
                                        regime_thresholds=thresholds)
    frame["close"] = prices
    frame["ma20"] = prices.rolling(20).mean()
    frame["ma120"] = prices.rolling(120).mean()
    # Production ranks all closes at or below today's close, including ties.
    frame["quantile"] = prices.rolling(TRADING_DAYS_2Y).rank(method="max", pct=True)
    return frame


def asof_evidence(frame, day, side_rate, low):
    import pandas as pd

    cutoff = pd.Timestamp(day)
    row = frame.loc[cutoff]
    if row.regime == "unknown" or pd.isna(row["quantile"]):
        return None
    medians = {}
    for h in (20, 60):
        # The first qualified close on/after an analog's target date is at or before
        # cutoff, since cutoff IS a row in this calendar. Later labels cannot enter.
        mature = frame.loc[:cutoff - pd.Timedelta(days=h)]
        observed = mature.loc[mature.regime == row.regime, f"fwd_{h}d"].dropna()
        if observed.empty:
            return None
        median = Decimal(str(observed.median()))
        medians[f"{h}d"] = 100 * ((1 + median) * (1 - side_rate) - (1 + side_rate))
    spot, ma20, ma120 = row.close, row.ma20, row.ma120
    return classify_evidence(medians, spot, ma20, ma120, Decimal(str(row["quantile"])), low, row.regime == "crash")


def chronological_cases(root, costs, policies=(None,)):
    study = root / RUNS["before"]
    seals = json.loads((study / "study-seal.json").read_bytes())["files"]
    thresholds = sealed_thresholds(root)
    calendars, rates = sealed_market(root, costs, seals)
    frames = {sym: market_frame(marks, sym, thresholds) for sym, (_, marks) in calendars.items()}
    histories = {sym: session_history(sym, *calendar, thresholds) for sym, calendar in calendars.items()}
    fit, holdout, counts = [], [], Counter()
    seen = set()
    for split, symbol, day, old in sorted(original_actions()):
        key = (symbol, day)
        if key in seen:
            raise ValueError(f"duplicate archived decision: {key}")
        seen.add(key)
        counts[f"{split}_transcripts"] += 1
        days, marks = calendars[symbol]
        i = bisect_left(days, day)
        if i >= len(days) or days[i] != day or marks[i] is None:
            counts[f"{split}_unobserved_market_date"] += 1
            continue
        evidence = asof_evidence(frames[symbol], day, rates[symbol], thresholds["low_quantile_threshold"])
        if evidence is None:
            counts[f"{split}_missing_distribution"] += 1
            continue
        origin = marks[i + 1] if i + 1 < len(marks) else None
        window = ResearchWindow(origin, tuple(marks[i + 2:]), Decimal(1), Decimal(1), "modeled_cost",
                                "missing_next_close", rates[symbol], HorizonInputs(day, marks[i], histories[symbol]))
        for horizons in policies:
            policy = window_policy(horizons)
            try:
                result = score_window(window, horizons)
            except HorizonUnavailable as exc:
                counts[f"{split}_unscored_{policy}: {exc}"] += 1
                continue
            if result.missing:
                counts[f"{split}_unscored_{policy}: {result.missing}"] += 1
            elif split == "fit" and window.future[result.horizons.h_long - 1].at >= date(2025, 1, 1):
                counts[f"purged_{policy}"] += 1
            else:
                (fit if split == "fit" else holdout).append(
                    CalibrationCase(f"{symbol}_{day}", evidence, policy, result.horizons, old, result.scores))
    return fit, holdout, counts
